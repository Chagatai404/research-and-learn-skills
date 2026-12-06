"""Backward closure and bounded AND/OR route search.

A route picks one group per required node; its cost is the sum over the unique required
nodes. plan_routes builds a greedy incumbent, then runs branch-and-bound over the OR
decisions; if the budget runs out it flags every route exact=False. oracle_routes
enumerates every selection.
"""
from __future__ import annotations

from itertools import product

from runtime.contracts import REQUIRED_LEVELS, require_known
from runtime.frontier.state import satisfaction

DEFAULT_MINUTES = 10
RETRIEVE_MINUTES = 5
MAX_ORACLE_CHOICES = 12
EPSILON = 1e-9
SMALL_DECISIONS = 12      # up to this many OR nodes, also search for the next best routes
BOUND_NODES = 32          # undecided OR nodes the lower bound looks at
FLIPS = 32                # greedy re-completions tried around the incumbent
WORK = 400_000            # node-expansions: budget = WORK // closure size
MIN_BUDGET = 200


class _Problem:
    """Classification of the nodes of one goal, computed only for nodes that are visited."""

    def __init__(self, graph, goal, states, excluded=()):
        graph.validate()
        self.level = require_known(goal.get("level", "routine"), REQUIRED_LEVELS, "level")
        self.graph, self.states, self.excluded = graph, states, frozenset(excluded)
        self._status: dict = {}
        self._options: dict = {}
        self._cost: dict = {}
        self.targets = list(dict.fromkeys(goal.get("targets") or []))
        # Groups attached to the goal ID itself make a zero-cost virtual root.
        goal_id = goal.get("id")
        self.virtual = goal_id if goal_id not in graph.nodes and graph.alternatives(goal_id) else None
        self.missing = sorted(t for t in self.targets if t not in graph.nodes)
        roots = [t for t in self.targets if t in graph.nodes and self.status(t) != "done"]
        if self.virtual:
            roots.append(self.virtual)
        self.roots = sorted(roots)
        self.feasible = bool(self.targets or self.virtual) and not self.missing and not self.excluded & set(roots)

    def status(self, key):
        found = self._status.get(key)
        if found is None:
            if key == self.virtual:
                found = "gap"
            else:
                task = self.graph.nodes[key].get("kind") == "task"
                found = satisfaction(self.states.get(key), "routine" if task else self.level)
            self._status[key] = found
        return found

    def cost(self, key):
        found = self._cost.get(key)
        if found is None:
            found = 0.0
            if key != self.virtual:
                node = self.graph.nodes[key]
                minutes = node.get("est_minutes", DEFAULT_MINUTES)
                if self.status(key) == "retrieve":
                    minutes = min(minutes, RETRIEVE_MINUTES)
                found = float(minutes + node.get("friction_minutes", 0) + node.get("cost_minutes", 0))
            self._cost[key] = found
        return found

    def options(self, key):
        """Feasible (group ID or None, unsatisfied members) pairs. Retrieval needs no ancestors."""
        found = self._options.get(key)
        if found is None:
            groups = self.graph.alternatives(key)
            if self.status(key) == "retrieve" or not groups:
                found = [(None, ())]
            else:
                found = []
                for item in groups:
                    members = tuple(m for m in item["members"] if self.status(m) != "done")
                    if not self.excluded.intersection(members):
                        found.append((item["group"], members))
            self._options[key] = found
        return found

    def route(self, required, choices):
        ids = tuple(sorted(k for k in required if k != self.virtual))
        return {"required": ids, "cost": sum(self.cost(k) for k in ids), "exact": True,
                "choices": dict(sorted(choices.items()))}


def _order(route):
    return (route["cost"], len(route["required"]), route["required"],
            tuple(route["choices"].items()))


def _keep(found, route, limit):
    old = found.get(route["required"])
    if old is None or _order(route) < _order(old):
        found[route["required"]] = route
    if len(found) > limit:
        del found[max(found.values(), key=_order)["required"]]


def backward_slice(graph, goal: dict, states: dict) -> dict:
    """Lazy closure from the targets, over all alternatives, stopping at met levels.

    Stale or due nodes are unresolved (they need retrieval) but are not expanded.
    """
    problem = _Problem(graph, goal, states)
    queue = [t for t in problem.targets if t in graph.nodes]
    if problem.virtual:
        queue += [m for g in graph.alternatives(problem.virtual) for m in g["members"]]
    seen, satisfied = set(), set()
    while queue:
        key = queue.pop()
        if key in seen:
            continue
        seen.add(key)
        status = problem.status(key)
        if status == "done":
            satisfied.add(key)
        elif status == "gap":
            for item in graph.alternatives(key):
                queue.extend(item["members"])
    return {"nodes": sorted(seen), "satisfied": sorted(satisfied),
            "unresolved": sorted(seen - satisfied), "missing": problem.missing}


class _Search:
    """The OR decisions of one problem over integer bitsets.

    Bit i is node order[i]; parents always have lower indexes than their prerequisites, so
    deciding OR nodes in index order knows whether each one is required. A mask holds every
    node already forced by the decisions taken, so its cost is a lower bound on any completion.
    """

    def __init__(self, problem):
        order, seen = [], set()
        stack = [(key, False) for key in reversed(problem.roots)]
        while stack:  # postorder: prerequisites first
            key, expanded = stack.pop()
            if expanded:
                order.append(key)
            elif key not in seen:
                seen.add(key)
                stack.append((key, True))
                children = {m for _, members in problem.options(key) for m in members}
                stack.extend((m, False) for m in sorted(children, reverse=True))
        # Feasibility is exact on a DAG, so no later choice can reach a dead end.
        feasible: dict = {}
        for key in order:
            options = [o for o in problem.options(key) if all(m in feasible for m in o[1])]
            if options:
                feasible[key] = options
        self.feasible = all(root in feasible for root in problem.roots)
        if not self.feasible:
            return
        order.reverse()
        self.order = order = [key for key in order if key in feasible]
        index = {key: i for i, key in enumerate(order)}
        self.problem = problem
        weights = [problem.cost(key) for key in order]
        self.width = (len(order) + 7) // 8
        self.tables = []  # per byte of a mask: cost of each of its 256 values
        for start in range(0, len(order), 8):
            table = [0.0]
            for weight in weights[start:start + 8]:
                table += [total + weight for total in table]
            self.tables.append(table + [0.0] * (256 - len(table)))

        # forced[i]: required whenever i is. greedy[i]: i plus the cheapest-looking completion.
        forced, greedy = [0] * len(order), [0] * len(order)
        self.options: list = [None] * len(order)  # [name, member mask, forced mask, greedy mask]
        self.single = [None] * len(order)
        self.decisions = 0
        for i in range(len(order) - 1, -1, -1):
            options = []
            for name, members in feasible[order[i]]:
                direct = must = likely = 0
                for member in members:
                    j = index[member]
                    direct |= 1 << j
                    must |= forced[j]
                    likely |= greedy[j]
                options.append((name, direct, must, likely))
            bit = 1 << i
            if len(options) == 1:
                self.single[i] = options[0][0]
                forced[i], greedy[i] = bit | options[0][2], bit | options[0][3]
            else:
                common = options[0][2]
                for option in options[1:]:
                    common &= option[2]
                forced[i] = bit | common
                greedy[i] = bit | min(options, key=lambda o: (self.weigh(o[3]), o[0]))[3]
                self.options[i] = options
                self.decisions |= bit
        self.start = 0
        for root in problem.roots:
            self.start |= forced[index[root]]

    def weigh(self, mask):
        return sum(map(list.__getitem__, self.tables, mask.to_bytes(self.width, "little")))

    def undecided(self, mask, position):
        return (mask & self.decisions) >> position << position

    def free(self, i, mask):
        """An option whose members are all required anyway adds nothing, so it dominates."""
        for option in self.options[i]:
            if option[1] & mask == option[1]:
                return option
        return None

    def ranked(self, i, mask):
        return sorted(self.options[i], key=lambda o: (self.weigh(o[3] & ~mask), o[0]))

    def complete(self, mask, position, chosen, flips=None):
        """Greedy completion from `position`; `flips` forces the option of given nodes."""
        while True:
            pending = self.undecided(mask, position)
            if not pending:
                return mask, chosen
            i = (pending & -pending).bit_length() - 1
            name = flips.get(i) if flips else None
            if name is None:
                option = self.free(i, mask) or self.ranked(i, mask)[0]
            else:
                option = next(o for o in self.options[i] if o[0] == name)
            mask |= option[2]
            chosen = (i, option[0], chosen)
            position = i + 1

    def bound(self, mask, cost, position):
        """Admissible: forced cost plus the cheapest option of undecided nodes.

        Minima are added only for nodes whose options cannot share a new node; otherwise
        only the largest one counts.
        """
        pending = self.undecided(mask, position)
        total = largest = used = 0
        for _ in range(BOUND_NODES):
            if not pending:
                break
            low = pending & -pending
            pending ^= low
            i = low.bit_length() - 1
            if self.free(i, mask):
                continue
            support, cheapest = 0, None
            for option in self.options[i]:
                new = option[2] & ~mask
                support |= new
                extra = self.weigh(new)
                if cheapest is None or extra < cheapest:
                    cheapest = extra
            largest = max(largest, cheapest)
            if not support & used:
                used |= support
                total += cheapest
        return cost + max(total, largest)

    def route(self, mask, chosen):
        names = {}
        while chosen:
            i, name, chosen = chosen
            names[self.order[i]] = name
        required = []
        while mask:
            low = mask & -mask
            mask ^= low
            i = low.bit_length() - 1
            required.append(self.order[i])
            if self.single[i] is not None:
                names[self.order[i]] = self.single[i]
        return self.problem.route(required, names)


def _flip_decisions(search, found, keep, limit):
    """Re-complete greedily with one choice of the best route changed; adopt improvements.

    Gives the alternative routes and improves the incumbent when the search cannot finish.
    """
    best = min(found.values(), key=_order)
    index = {key: i for i, key in enumerate(search.order)}
    tried, spent = set(), 0
    improved = True
    while improved:
        improved = False
        taken = {index[k]: name for k, name in best["choices"].items()
                 if search.options[index[k]] is not None}
        for i in sorted(taken):
            for option in search.options[i]:
                flip = (i, option[0])
                if option[0] == taken[i] or flip in tried:
                    continue
                if spent >= limit:
                    return
                tried.add(flip)
                spent += 1
                # Keep the earlier decisions, change this one, then complete greedily.
                flips = {j: name for j, name in taken.items() if j < i}
                flips[i] = option[0]
                route = search.route(*search.complete(search.start, 0, None, flips))
                _keep(found, route, keep)
                if _order(route) < _order(best):
                    best, improved = route, True
                    break
            if improved:
                break


def _branch_and_bound(search, found, keep, budget):
    """Depth-first over OR decisions only; forced nodes never count. True if truncated."""
    # Small problems prune to the beam-th route to keep alternatives; large ones to the best.
    small = bin(search.decisions).count("1") <= SMALL_DECISIONS

    def threshold():
        if small:
            return max(r["cost"] for r in found.values()) if len(found) >= keep else float("inf")
        return min(r["cost"] for r in found.values())

    limit = threshold()
    cost = search.weigh(search.start)
    stack = [(search.bound(search.start, cost, 0), search.start, cost, 0, None)]
    expansions = 0
    while stack:
        lower, mask, cost, position, chosen = stack.pop()
        if lower > limit + EPSILON:  # strict: ties are explored so _order decides them
            continue
        while True:
            pending = search.undecided(mask, position)
            if not pending:
                if cost <= limit + EPSILON:
                    _keep(found, search.route(mask, chosen), keep)
                    limit = threshold()
                break
            i = (pending & -pending).bit_length() - 1
            option = search.free(i, mask)
            if option:
                chosen, position = (i, option[0], chosen), i + 1
                continue
            children = []
            for option in search.ranked(i, mask):
                if expansions >= budget:
                    return True
                expansions += 1
                child = mask | option[2]
                spent = cost + search.weigh(option[2] & ~mask)
                lower = search.bound(child, spent, i + 1)
                if lower <= limit + EPSILON:
                    children.append((lower, child, spent, i + 1, (i, option[0], chosen)))
            stack.extend(reversed(children))  # cheapest-looking child is popped first
            break
    return False


def plan_routes(graph, goal: dict, states: dict, beam: int = 8, max_expansions: int = 20000,
                excluded=frozenset()) -> list:
    """Up to `beam` routes, cheapest first, ties by (cost, size, sorted IDs).

    A greedy incumbent is built first, so a feasible route is returned at any budget. The
    effective budget is `max_expansions`, lowered for large closures (see _budget).
    exact=True means the search finished, so the first route has minimum cost. An empty list
    means no feasible route exists.
    """
    problem = _Problem(graph, goal, states, excluded)
    if not problem.feasible:
        return []
    search = _Search(problem)
    if not search.feasible:
        return []
    found: dict = {}
    _keep(found, search.route(*search.complete(search.start, 0, None)), beam)
    budget = _budget(len(search.order), max_expansions)
    _flip_decisions(search, found, beam, min(budget, FLIPS))
    truncated = _branch_and_bound(search, found, beam, budget)
    routes = sorted(found.values(), key=_order)
    # Pruning against the incumbent proves only the cheapest route. Alternatives are feasible
    # and retained for the learner, but their rank is not proven, so they are never "exact".
    for index, route in enumerate(routes):
        route["exact"] = index == 0 and not truncated
    return routes


def _budget(nodes, max_expansions):
    """Deterministic: bigger closures cost more per expansion, so they get fewer."""
    return min(max_expansions, max(MIN_BUDGET, WORK // max(nodes, 1)))


def oracle_routes(graph, goal: dict, states: dict, excluded=frozenset()) -> list:
    """Exhaustive reference: every combination of group choices, cheapest first."""
    problem = _Problem(graph, goal, states, excluded)
    if not problem.feasible:
        return []
    reachable, queue = set(), list(problem.roots)
    while queue:
        key = queue.pop()
        if key not in reachable:
            reachable.add(key)
            queue.extend(m for _, members in problem.options(key) for m in members)
    points = sorted(k for k in reachable if len(problem.options(k)) > 1)
    if len(points) > MAX_ORACLE_CHOICES:
        raise ValueError(f"oracle supports at most {MAX_ORACLE_CHOICES} OR choices; got {len(points)}")
    found: dict = {}
    for picks in product(*(range(len(problem.options(k))) for k in points)):
        selected = dict(zip(points, picks))
        required, choices, queue = set(), {}, list(problem.roots)
        while queue:
            key = queue.pop()
            if key in required:
                continue
            required.add(key)
            options = problem.options(key)
            if not options:
                break  # infeasible selection
            name, members = options[selected.get(key, 0)]
            if name is not None:
                choices[key] = name
            queue.extend(members)
        else:
            route = problem.route(required, choices)
            old = found.get(route["required"])
            if old is None or _order(route) < _order(old):
                found[route["required"]] = route
    return sorted(found.values(), key=_order)
