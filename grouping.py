"""Grouping helper shared by the similar-videos and similar-3D-models searches."""

from __future__ import annotations


def cluster(n: int, edges: list) -> list[list[int]]:
    """Groups where EVERY PAIR is a match (linking A~B and B~C alone could chain A to a C
    that looks nothing like it). `edges` only holds pairs already within the threshold."""
    adjacent: dict[int, set] = {}
    for i, j, _d in edges:
        adjacent.setdefault(i, set()).add(j)
        adjacent.setdefault(j, set()).add(i)
    parent = {k: k for k in adjacent}

    def root(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, j, _d in edges:
        a, b = root(i), root(j)
        if a != b:
            parent[a] = b
    comps: dict[int, list[int]] = {}
    for k in adjacent:
        comps.setdefault(root(k), []).append(k)
    out = []
    for members in comps.values():
        rest = sorted(members)
        while len(rest) >= 2:
            near = {m: [o for o in rest if o in adjacent[m]] for m in rest}
            centre = max(rest, key=lambda m: (len(near[m]), -m))
            if not near[centre]:
                break
            group = [centre]
            for o in sorted(near[centre]):
                if all(o in adjacent[m] for m in group):
                    group.append(o)
            group.sort()
            out.append(group)
            rest = [m for m in rest if m not in group]
    return out
