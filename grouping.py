"""Grouping helpers shared by the similar-pictures, similar-videos and
similar-3D-models searches, and by the music search.

cluster(): partition nodes into groups where EVERY PAIR is a match.
UnionFind: the disjoint-set forest the matchers used to carry private
copies of (music.py's and images.py's _find were the same code).

Standard library only.
"""

from __future__ import annotations


class UnionFind:
    """Disjoint-set forest with path halving.

    Seed it with every key first (find() on an unknown key is a KeyError);
    union() joins two keys and groups() lists the resulting sets. music.py
    (grouping tracks into tune groups) and cluster() below used to each
    carry their own copy of the find() loop - this is that code once.
    """

    __slots__ = ("_parent",)

    def __init__(self, keys=()) -> None:
        self._parent: dict = {k: k for k in keys}

    def find(self, x):
        parent = self._parent
        while parent[x] != x:
            parent[x] = parent[parent[x]]        # path halving: flatten on the way up
            x = parent[x]
        return x

    def union(self, a, b) -> bool:
        """Join the sets of a and b. False when they were already together."""
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        self._parent[ra] = rb
        return True

    def groups(self) -> dict:
        """{root: [keys]} for every seeded key (insertion order)."""
        out: dict = {}
        for k in list(self._parent):
            out.setdefault(self.find(k), []).append(k)
        return out


def cluster(n: int, edges: list, min_size: int = 1) -> list[list[int]]:
    """Groups where EVERY PAIR is a match (linking A~B and B~C alone could chain A to a C
    that looks nothing like it). `edges` only holds pairs already within the threshold,
    as (i, j, distance); `n` is the caller's total node count - nodes WITHOUT edges are
    not grouped, they have no match at all.

    Greedy: take the best-connected node as centre, grow a clique around it, emit it,
    repeat. A node that cannot join the clique it was stranded next to (it is linked
    to the centre but not to every member of the emitted group) is emitted as a
    1-element group instead of vanishing: the consumers show every matched file, and
    a 1-file group simply says "this one has no clique partner".

    min_size: groups smaller than this are left out of the result. The default (1)
    keeps the stranded singletons (models.py shows them); the picture and video
    searches pass 2, because a review window row with one file has nothing to compare.

    Returns groups in emission order, each sorted; with min_size=1 every node that has
    at least one edge appears in exactly one group.
    """
    adjacent: dict[int, set] = {}
    for i, j, _d in edges:
        if i == j:
            continue                             # a self-edge would make its own "neighbour"
        adjacent.setdefault(i, set()).add(j)
        adjacent.setdefault(j, set()).add(i)
    uf = UnionFind(adjacent.keys())
    for i, j, _d in edges:
        if i != j:
            uf.union(i, j)
    comps: dict[int, list[int]] = {}
    for k in adjacent:
        comps.setdefault(uf.find(k), []).append(k)
    out = []
    for members in comps.values():
        rest = sorted(members)
        while rest:
            near = {m: sorted(o for o in rest if o in adjacent[m]) for m in rest}
            centre = max(rest, key=lambda m: (len(near[m]), -m))
            group = [centre]
            for o in near[centre]:
                if all(o in adjacent[m] for m in group):
                    group.append(o)              # every PAIR must be close
            group.sort()
            if len(group) >= min_size:
                out.append(group)                # >= 1 member always: nobody is dropped (min_size=1)
            rest = [m for m in rest if m not in group]
    return out


if __name__ == "__main__":
    # The drop case, seen live before the fix: edges 3-4, 3-5, 3-6, 4-5 put node 6 in
    # the component, the greedy centre (3) emits clique [3, 4, 5], and the old loop
    # exited with rest == [6] without emitting it - a matched file in no group at all.
    out = cluster(7, [(3, 4, 1.0), (3, 5, 1.0), (3, 6, 1.0), (4, 5, 1.0)])
    assert sorted(out) == [[3, 4, 5], [6]], out
    assert sorted(m for g in out for m in g) == [3, 4, 5, 6], out      # nobody dropped

    # min_size=2 drops the stranded singletons but keeps every real group.
    out = cluster(7, [(3, 4, 1.0), (3, 5, 1.0), (3, 6, 1.0), (4, 5, 1.0)], min_size=2)
    assert out == [[3, 4, 5]], out
    assert cluster(3, [(0, 1, 1.0), (1, 2, 1.0)], min_size=2) == [[0, 1]]
    assert cluster(5, [(1, 2, 1.0), (1, 3, 1.0), (1, 4, 1.0)], min_size=2) == [[1, 2]]
    assert cluster(4, [(0, 1, 1.0)], min_size=1) == [[0, 1]]

    # A chain 0-1-2: 0 and 2 never meet, so one pair groups and the other is a singleton.
    out = cluster(3, [(0, 1, 1.0), (1, 2, 1.0)])
    assert sorted(out) == [[0, 1], [2]], out

    # A star 1-2, 1-3, 1-4: the centre groups with its best partner only; 3 and 4 are
    # linked to the centre but not to each other, so they end up as singletons.
    out = cluster(5, [(1, 2, 1.0), (1, 3, 1.0), (1, 4, 1.0)])
    assert sorted(out) == [[1, 2], [3], [4]], out

    # No edges / no nodes / self-edges: nothing to group.
    assert cluster(10, []) == []
    assert cluster(0, []) == []
    assert cluster(6, [(5, 5, 0.0)]) == []

    # A fully linked set is one clique; duplicate and reversed edges change nothing.
    assert cluster(4, [(0, 1, 1.0), (0, 2, 1.0), (0, 3, 1.0),
                       (1, 2, 1.0), (1, 3, 1.0), (2, 3, 1.0)]) == [[0, 1, 2, 3]]
    out = cluster(2, [(0, 1, 1.0), (1, 0, 1.0), (0, 1, 2.0)])
    assert out == [[0, 1]], out

    # Invariants on a mixed graph: every node with an edge exactly once, every group a
    # clique, and the result is deterministic.
    edges = [(0, 1, 2.0), (1, 2, 3.0), (2, 3, 2.0), (3, 4, 9.0), (0, 4, 2.0),
             (5, 6, 1.0), (6, 7, 1.0), (5, 7, 1.0), (7, 8, 5.0), (9, 10, 1.0)]
    adjacent: dict[int, set] = {}
    for i, j, _d in edges:
        adjacent.setdefault(i, set()).add(j)
        adjacent.setdefault(j, set()).add(i)
    out = cluster(11, edges)
    assert out == cluster(11, edges), "cluster must be deterministic"
    seen: list[int] = []
    for g in out:
        assert len(g) >= 1
        assert g == sorted(g)
        assert len(set(g)) == len(g)
        for a in g:
            for b in g:
                if a < b:
                    assert b in adjacent[a], (g, a, b)   # every pair must be linked
        seen.extend(g)
    assert sorted(seen) == sorted(adjacent), (seen, sorted(adjacent))
    assert 8 in seen, seen                               # 8 has an edge (7-8): must appear

    # UnionFind.
    uf = UnionFind("abcde")
    assert uf.union("a", "b") is True
    assert uf.union("b", "a") is False                   # already together
    assert uf.union("c", "d") is True
    assert uf.find("a") == uf.find("b") != uf.find("c")
    assert uf.union("b", "d") is True                    # merges the two sets
    assert uf.find("a") == uf.find("d") != uf.find("e")
    grp = uf.groups()
    assert sorted(sorted(v) for v in grp.values()) == [["a", "b", "c", "d"], ["e"]], grp
    # A long chain still finds correctly (path halving keeps it near-flat).
    uf2 = UnionFind(range(100))
    for x in range(99):
        uf2.union(x, x + 1)
    assert uf2.find(0) == uf2.find(99)
    assert list(uf2.groups().values()) == [list(range(100))]

    print("grouping OK")
