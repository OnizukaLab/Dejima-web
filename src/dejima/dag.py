"""Dependency graph of views and flows (design §7.8).

Nodes are ``view:<name>`` and ``flow:<name>``. A derived view depends on the views it reads; a flow depends on
its source views and writes its target view. Change detection and delta propagation follow the edges in
topological order (``ivm.Maintainer`` refreshes the inputs of a node before the node); a cycle is a definition
error (``dsl.load_project``). Nothing here is application specific.
"""
from __future__ import annotations

from .dsl import Project, view_sources


def inputs(proj: Project) -> dict[str, list[str]]:
    """node -> the nodes it reads."""
    g: dict[str, list[str]] = {}
    for name, v in proj.views.items():
        g[f"view:{name}"] = [f"view:{s}" for s in view_sources(v) if s in proj.views]
    for name, f in proj.flows.items():
        g[f"flow:{name}"] = [f"view:{s}" for s in f.sources]
    return g


def writes(proj: Project) -> dict[str, str]:
    """flow node -> the view node it writes."""
    return {f"flow:{n}": f"view:{f.target}" for n, f in proj.flows.items()}


def topo_order(proj: Project, roots: list[str] | None = None) -> list[str]:
    """Nodes in dependency order (inputs first); with `roots`, only the roots and what they read."""
    g = inputs(proj)
    out: list[str] = []
    state: dict[str, int] = {}

    def visit(n: str, path: tuple):
        if state.get(n) == 2:
            return
        if state.get(n) == 1:
            raise ValueError(f"dependency cycle: {' -> '.join(path + (n,))}")
        state[n] = 1
        for m in g.get(n, []):
            visit(m, path + (n,))
        state[n] = 2
        out.append(n)

    for n in roots if roots is not None else sorted(g):
        visit(n, ())
    return out


def downstream(proj: Project, node: str) -> list[str]:
    """Every node that (transitively) reads `node`, in dependency order."""
    g = inputs(proj)
    hit = {node}
    order = topo_order(proj)
    for n in order:
        if any(m in hit for m in g.get(n, [])):
            hit.add(n)
    return [n for n in order if n in hit and n != node]
