"""LGH-enhanced quantum computing simulation (Lopez Governance Horizon).

Joshua L. Lopez / DCGP.AI. Numpy-only port of the single-file QuTiP script:
2-qubit density-matrix evolution with dissipation, a variational ansatz,
LGH governance metrics, and a Fisher-Rao-style gradient step on theta.
Outputs are plain JSON and the ansatz is exportable as OpenQASM 2.0, so
Qiskit (QuantumCircuit.from_qasm_str), Cirq and any other language can consume it.
"""
from __future__ import annotations

import numpy as np

SX = np.array([[0, 1], [1, 0]], dtype=complex)
SY = np.array([[0, -1j], [1j, 0]], dtype=complex)
SZ = np.array([[1, 0], [0, -1]], dtype=complex)
I2 = np.eye(2, dtype=complex)
CNOT = np.array([[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 0, 1], [0, 0, 1, 0]], dtype=complex)

H = np.kron(SX, SX) + 0.5 * (np.kron(SZ, I2) + np.kron(I2, SZ))
C_OPS = [0.05 * np.kron(SX, I2), 0.05 * np.kron(I2, SX)]
METRIC_KEYS = ["horizon_pressure", "guarded_margin", "authority",
               "rescue_window", "coherence", "meta_recursion_score"]


class LGHGovernance:
    def __init__(self):
        self.horizon_pressure = 0.976
        self.guarded_margin = 0.0238
        self.authority = 1.05
        self.rescue_window = 0.0562
        self.coherence = 0.5123
        self.meta_recursion_score = 0.0027

    def update(self, fidelity_delta: float) -> None:
        self.authority = float(np.clip(self.authority - 0.001 * (1 - fidelity_delta), 0.0, 1.5))
        self.horizon_pressure = float(np.clip(
            0.976 + 0.002 * (1 - self.guarded_margin), 0.95, 0.99))
        if self.guarded_margin < 0.03:
            self.rescue_window = 0.0562 * (1 - self.guarded_margin / 0.03)
        else:
            self.rescue_window *= 0.95
        self.rescue_window = float(np.clip(self.rescue_window, 0.01, 0.15))
        self.guarded_margin = float(np.clip(
            self.guarded_margin + 0.01 * self.rescue_window * fidelity_delta, 0.01, 0.03))
        self.coherence = float(np.clip(
            self.coherence + 0.05 * self.rescue_window * fidelity_delta, 0.5, 0.95))
        if self.guarded_margin > 0.021:
            self.meta_recursion_score += 0.0001 * self.coherence
        self.meta_recursion_score = float(np.clip(self.meta_recursion_score, 0.0, 0.5))

    def metrics(self) -> dict:
        return {k: getattr(self, k) for k in METRIC_KEYS}


def _rot(P, a):
    return np.cos(a / 2) * I2 - 1j * np.sin(a / 2) * P


def ansatz_unitary(theta) -> np.ndarray:
    """RY, RZ on each qubit, then CNOT(0 -> 1)."""
    t = np.asarray(theta, dtype=float)
    u0 = _rot(SZ, t[1]) @ _rot(SY, t[0])
    u1 = _rot(SZ, t[3]) @ _rot(SY, t[2])
    return CNOT @ np.kron(u0, u1)


def ansatz_qasm(theta) -> str:
    t = [float(x) for x in theta]
    return ("OPENQASM 2.0;\ninclude \"qelib1.inc\";\nqreg q[2];\n"
            f"ry({t[0]!r}) q[0];\nrz({t[1]!r}) q[0];\n"
            f"ry({t[2]!r}) q[1];\nrz({t[3]!r}) q[1];\ncx q[0],q[1];\n")


def _lindblad(rho):
    out = -1j * (H @ rho - rho @ H)
    for c in C_OPS:
        cd = c.conj().T
        out += c @ rho @ cd - 0.5 * (cd @ c @ rho + rho @ cd @ c)
    return out


def dissipate(rho, t=0.01, steps=4):
    dt = t / steps
    for _ in range(steps):
        k1 = _lindblad(rho)
        k2 = _lindblad(rho + 0.5 * dt * k1)
        k3 = _lindblad(rho + 0.5 * dt * k2)
        k4 = _lindblad(rho + dt * k3)
        rho = rho + dt / 6 * (k1 + 2 * k2 + 2 * k3 + k4)
    return rho


def _fidelity(rho):
    return float(rho[0, 0].real)  # overlap with |00><00|


def run(n_cycles: int = 200, seed: int | None = None, lr: float = 0.1) -> dict:
    rng = np.random.default_rng(seed)
    g = rng.normal(size=(4, 4)) + 1j * rng.normal(size=(4, 4))
    rho0 = g @ g.conj().T
    rho0 /= np.trace(rho0)
    theta = rng.uniform(0, 2 * np.pi, 4)
    gov, rho = LGHGovernance(), rho0.copy()
    history, trajectory, fids = [], [], []

    def fid_of(th):
        u = ansatz_unitary(th)
        return _fidelity(u @ rho0 @ u.conj().T)

    for _ in range(max(1, n_cycles)):
        u = ansatz_unitary(theta)
        rho = dissipate(u @ rho @ u.conj().T)
        rho = (rho + rho.conj().T) / 2
        rho /= np.trace(rho).real
        f = _fidelity(rho)
        gov.update(f)
        m = gov.metrics()
        history.append(m)
        fids.append(f)
        trajectory.append([m["authority"] - 0.5, m["coherence"] - 0.5])
        # gradient ascent on fidelity (finite differences)
        grad = np.array([(fid_of(theta + e) - fid_of(theta - e)) / 2e-4
                         for e in np.eye(4) * 1e-4])
        theta = theta + lr * grad
    return {
        "n_cycles": len(history),
        "theta": theta.tolist(),
        "final_fidelity": fids[-1],
        "final_metrics": history[-1],
        "metrics_history": history,
        "fidelity_history": fids,
        "trajectory": trajectory,
        "qasm": ansatz_qasm(theta),
    }


# --- Contact-Willow 12,705Q Grid Q 16-wire coupling -------------------------
import json as _json
import os as _os
import re as _re

_ROT = _re.compile(r"^(ry|rz)\(([-+0-9.eE]+)\)(\s+q\[\d+\];)\s*$", _re.M)


def willow_template(path: str | None = None) -> str:
    """OpenQASM 3 of ID9-CONTACT-WILLOW-12705Q-GRIDQ16.

    The wire angles are not stored in this public repo: pass `qasm3` in the
    request, or point WILLOW_GRIDQ_PATH at gridq_16wire_circuits.json.
    """
    path = path or _os.environ.get("WILLOW_GRIDQ_PATH", "")
    if not path or not _os.path.isfile(path):
        raise FileNotFoundError("willow_template_not_configured")
    with open(path) as f:
        data = _json.load(f)
    want = data.get("active_id", "ID9-CONTACT-WILLOW-12705Q-GRIDQ16")
    for c in data.get("circuits", []):
        if c.get("id") == want and c.get("qasm3"):
            return c["qasm3"]
    raise FileNotFoundError("willow_circuit_not_found")


def govern_scale(metrics: dict) -> float:
    """LGH -> angle scale. Assumed mapping: 1 + rescue_window * (coherence - 0.5).
    It is 1.0 at the LGH rest state; change it here if the real rule differs."""
    return 1.0 + metrics["rescue_window"] * (metrics["coherence"] - 0.5)


def govern_willow(qasm3: str, metrics: dict) -> str:
    s = govern_scale(metrics)
    return _ROT.sub(lambda m: f"{m.group(1)}({float(m.group(2)) * s:.7f}){m.group(3)}", qasm3)


def run_willow(qasm3: str | None = None, n_cycles: int = 200, seed: int | None = None) -> dict:
    base = qasm3 or willow_template()
    sim = run(n_cycles, seed)
    m = sim["final_metrics"]
    return {
        "circuit_id": "ID9-CONTACT-WILLOW-12705Q-GRIDQ16",
        "scale": govern_scale(m),
        "lgh_final_metrics": m,
        "lgh_final_fidelity": sim["final_fidelity"],
        "qasm3": govern_willow(base, m),
    }
