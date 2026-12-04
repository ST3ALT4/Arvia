from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd
import torch
import torch.nn as nn
import torch.nn.functional as F


ARTIFACT_PATH = Path(__file__).resolve().parents[1] / "forecasting" / "artifacts" / "gcn_corr.pt"


class StockGraphCorrNet(nn.Module):
    """GCN-based correlation shrinkage network that denoises rolling correlation matrices."""

    def __init__(self, n_assets: int, emb_dim: int = 16):
        super().__init__()
        self.emb = nn.Parameter(torch.randn(n_assets, emb_dim) * 0.05)
        self.alpha = nn.Parameter(torch.tensor(-2.0))   # weight on graph-smoothed prior
        self.beta = nn.Parameter(torch.tensor(-2.0))    # weight on GCN message passing

    def forward(self, C: torch.Tensor) -> torch.Tensor:
        # Learned symmetric stock-affinity graph (normalized cosine similarity of embeddings)
        e = F.normalize(self.emb, p=2, dim=-1)
        A = torch.clamp(e @ e.T, -1.0, 1.0)
        # Graph propagation: smooth correlation across strongly linked peers
        row_norm = F.softmax(F.relu(e @ e.T) * 4.0, dim=-1)
        C_prop = 0.5 * (row_norm @ C + C @ row_norm.T)

        a = torch.sigmoid(self.alpha)
        b = torch.sigmoid(self.beta)
        out = (1.0 - a - b) * C + a * A + b * C_prop
        # Enforce unit diagonal & [-1, 1] bounds
        eye = torch.eye(C.shape[0], device=C.device, dtype=C.dtype)
        out = out * (1.0 - eye) + eye
        return torch.clamp(out, -1.0, 1.0)


def train_gcn_corr(start_date: str = "2012-01-01", cutoff: str = "2024-01-01",
                   win: int = 60, epochs: int = 150, lr: float = 0.02) -> Path:
    from market import providers
    from market.universe import TRAINING_UNIVERSE

    closes = {}
    for s in TRAINING_UNIVERSE:
        try:
            df = providers.get_history(s)
            df = df[(df.index >= start_date) & (df.index < cutoff)]
            if len(df) >= win * 2:
                closes[s] = df["Close"]
        except providers.DataUnavailable:
            continue

    px = pd.DataFrame(closes).sort_index().ffill()
    rets = np.log(px / px.shift(1)).dropna(how="all")
    syms = list(rets.columns)

    # Build rolling 60-day correlation pairs (C_t -> C_{t+60}) for non-overlapping blocks
    R_vals = rets.values
    blocks = []
    for start in range(0, len(R_vals) - win, win):
        sub = pd.DataFrame(R_vals[start:start + win], columns=syms)
        c = sub.corr(min_periods=20).fillna(0.0).to_numpy(copy=True)
        np.fill_diagonal(c, 1.0)
        blocks.append(c)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    C_seq = torch.tensor(np.stack(blocks), dtype=torch.float32, device=device)

    model = StockGraphCorrNet(len(syms), emb_dim=16).to(device)
    opt = torch.optim.Adam(model.parameters(), lr=lr, weight_decay=1e-4)

    X_c, Y_c = C_seq[:-1], C_seq[1:]
    for _ in range(epochs):
        opt.zero_grad()
        loss = sum(F.mse_loss(model(X_c[i]), Y_c[i]) for i in range(len(X_c))) / len(X_c)
        loss.backward()
        opt.step()

    with torch.no_grad():
        emp_np = rets.corr(min_periods=30).fillna(0.0).to_numpy(copy=True)
        np.fill_diagonal(emp_np, 1.0)
        full_emp = torch.tensor(emp_np, dtype=torch.float32, device=device)
        gcn_mat = model(full_emp).cpu().numpy()

    ARTIFACT_PATH.parent.mkdir(parents=True, exist_ok=True)
    torch.save({
        "symbols": syms,
        "matrix": gcn_mat,
        "state_dict": {k: v.cpu() for k, v in model.state_dict().items()},
        "device": str(device),
    }, ARTIFACT_PATH)
    load_gcn_corr.cache_clear()
    return ARTIFACT_PATH


@lru_cache(maxsize=1)
def load_gcn_corr() -> tuple[list[str], np.ndarray] | None:
    if not ARTIFACT_PATH.exists():
        return None
    ck = torch.load(ARTIFACT_PATH, map_location="cpu", weights_only=False)
    return ck["symbols"], ck["matrix"]
