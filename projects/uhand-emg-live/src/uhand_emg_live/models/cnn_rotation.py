"""The studio's CNN trained on rotation-aligned placements (models/*.npz that carry `rot_template`).

The armband's eight pods sit 45 degrees apart. How far the band is turned around the arm differs
from wear to wear, also by a fraction of a pod. This model was trained with every placement
turned back to a common reference, so before it can decide it has to know the turn of the
current placement:

  theta (pods, 1 = 45 degrees): reference channel c = sqrt(1-a) x[i] + sqrt(a) x[i+1],
  u = c - theta, i = floor(u), a = u - i   (a whole theta is a plain circular channel shift)

theta comes from the calibration, which here uses the prompts as labels: the channel covariance
of each gesture gives a power pattern (gesture x channel, log, centred both ways), and theta is
where that pattern correlates best with the template stored in the model file. After that the
calibration is the plain CNN's (channel levels and AdaBN), on the turned signal.

The turn is applied to the samples before the decoder: every channel goes through the same
linear filter, so turning before or after filtering gives the same windows.
"""
from __future__ import annotations

import glob
import os

import numpy as np

from .base import Decision, ModelSpec
from .cnn_net import CENTER, Placement
from .cnn_studio import StudioCNN

NCH = 8
GRID = np.round(np.arange(-4, 4, 0.05), 2)
SKIP = 8            # windows left out after a prompt changes (0.8 s: reaction and transition)
MIN_WINDOWS = 10    # per gesture, for its covariance
LOW_CORR = 0.4      # below this the pattern hardly resembles the template: say so


def matrix(theta: float) -> np.ndarray:
    """(8, 8) R with x_reference = R @ x_measured."""
    R = np.zeros((NCH, NCH))
    for c in range(NCH):
        u = c - theta
        i = int(np.floor(u))
        a = u - i
        R[c, i % NCH] += np.sqrt(1 - a)
        R[c, (i + 1) % NCH] += np.sqrt(a)
    return R


_RG = np.stack([matrix(t) for t in GRID])


def profile(C: np.ndarray, R: np.ndarray) -> np.ndarray:
    """C (K, 8, 8) covariance per gesture, R (..., 8, 8) -> log power pattern (..., K, 8), centred
    over channels and over gestures (takes out overall level and per-pod gain)."""
    L = np.log(np.einsum("...ci,kij,...cj->...kc", R, C, R) + 1e-9)
    return L - L.mean(-1, keepdims=True) - L.mean(-2, keepdims=True) + L.mean((-1, -2), keepdims=True)


def estimate(C: np.ndarray, template: np.ndarray) -> tuple[float, float]:
    """-> (theta in pods, its correlation with the template)."""
    z = profile(C, _RG).reshape(len(GRID), -1)
    t = template.ravel()
    r = (z @ t) / (np.linalg.norm(z, axis=1) * np.linalg.norm(t) + 1e-12)
    j = int(r.argmax())
    return float(GRID[j]), float(r[j])


def has_rotation(path: str) -> bool:
    try:
        with np.load(path) as d:
            return "rot_template" in d.files
    except (OSError, ValueError):
        return False


class RotatedCNN(StudioCNN):
    def __init__(self, path: str) -> None:
        super().__init__(path)
        with np.load(path) as d:
            self.template = d["rot_template"].astype(np.float64)        # (K, 8), rot_classes order
            labels = self.net.meta["labels"]
            self.rot_gestures = [labels.get(str(int(c)), str(int(c))) for c in d["rot_classes"]]
        ev = self.net.meta.get("eval_balanced_acc_by_extra_rotation", {}).get("사람 하나 빼기", {}).get("0.0", {}).get("정렬")
        self.info = (f"CNN · 밴드 회전 보정 · {', '.join(self.net.meta.get('people', []))}"
                     + (f" · 처음 보는 사람 예상 정확도 {100 * ev:.0f}%" if ev else ""))
        self.theta, self.corr = 0.0, 0.0
        self._R = np.eye(NCH)
        self._marks: list[tuple[int, str]] = []

    def feed(self, t: np.ndarray, x: np.ndarray) -> list[Decision]:
        x = (np.asarray(x, np.float64) - CENTER) @ self._R.T + CENTER
        return super().feed(t, x)

    # ------------------------------------------------------------ calibration (labelled by the prompts)
    def _turn(self, theta: float) -> None:
        self.theta, self._R = theta, matrix(theta)
        self.dec.reset()                     # the filter state belongs to the old turn

    def calibration_start(self) -> None:
        self._turn(0.0)                      # collect in physical channel order
        self._marks = []
        super().calibration_start()

    def calibration_mark(self, gesture: str) -> None:
        if self.dec.collecting:
            self._marks.append((len(self.dec.collected), gesture))

    def calibration_cancel(self) -> None:
        super().calibration_cancel()
        self._marks = []

    def calibration_finish(self) -> tuple[bool, str]:
        self.dec.collecting = False
        wins, self.dec.collected = self.dec.collected, []
        marks, self._marks = self._marks, []
        if len(wins) < 100:
            return False, "보정 실패: 신호가 부족합니다 (연결과 밴드를 확인하세요)"
        W = np.stack(wins).astype(np.float64)                             # (N, 8, WIN) filtered, physical order
        seg: dict[str, list[np.ndarray]] = {}
        for (a, g), (b, _) in zip(marks, marks[1:] + [(len(W), "")]):
            if g in self.rot_gestures and b - (a + SKIP) > 0:
                seg.setdefault(g, []).append(W[a + SKIP:b])
        got = {g: np.concatenate(v) for g, v in seg.items()}
        if all(len(got.get(g, ())) >= MIN_WINDOWS for g in self.rot_gestures):
            C = np.stack([np.einsum("ncl,ndl->cd", got[g], got[g]) / (got[g].shape[0] * got[g].shape[2])
                          for g in self.rot_gestures])
            theta, self.corr = estimate(C, self.template)
            note = f"회전 {theta:+.2f}칸({45 * theta:+.0f}°)"
            if self.corr < LOW_CORR:
                note += " · 패턴 일치 낮음(동작을 그림대로 했는지 확인)"
        else:
            theta, self.corr = 0.0, 0.0
            note = "회전 추정 못 함(동작 구간이 짧음), 0칸으로 둠"
        self._turn(theta)
        self.dec.placement = Placement.estimate(self.net, np.einsum("cj,njl->ncl", self._R, W))
        return True, f"창 {len(W)}개로 보정됨 · {note}"


def find(models_dir: str) -> list[ModelSpec]:
    return [ModelSpec(os.path.splitext(os.path.basename(p))[0], "CNN", p, lambda p=p: RotatedCNN(p))
            for p in sorted(glob.glob(os.path.join(models_dir, "*.npz"))) if has_rotation(p)]
