/**
 * What stable means, and how much of it a run has.
 *
 * Two things, and the split between them is M3.4's decision. THE CONTRACT is a
 * hard, exact assertion, `stabilityViolations`: nothing outside a relayout's
 * influence set changed at all. THE METRIC is a set of numbers over two
 * results, `measureStability`: how far the drawing moved and how much of it
 * rearranged. The contract governs the paths that keep coordinates and the
 * metric governs the fallback that recomputes them, which is the shape the M3.4
 * roadmap entry predicted and the reason both ship in one module rather than
 * one of them shipping later.
 *
 * WHY BOTH, said once. A contract alone certifies nothing about a full
 * relayout, because a run that recomputes everything is entitled to move
 * everything and the assertion passes without measuring the drawing. A metric
 * alone lets a regression land as long as it stays under the bar, which is how
 * stability becomes a claim rather than a test: the number goes up by four
 * percent per milestone and no run is the one that broke it. Each covers the
 * other's blind spot, and neither is a weaker version of the other.
 *
 * WHY THE CONTRACT IS SCOPED TO THE INFLUENCE SET AND NOT TO THE PATCH, which
 * is the part that has to survive insertion. Take hard anchoring literally:
 * untouched nodes hold their coordinates, the intra-rank order is fixed, and
 * M2.7 requires a minimum separation. Now insert one node into a rank between
 * two anchored neighbours exactly `nodeSep` apart. There is no coordinate for
 * it. The system is infeasible, and the only exits are moving an anchor (so
 * stability was never exact) or overlapping two boxes (so M2.7's invariant test
 * fails). That is not an edge case, it is the most common patch a pattern
 * generator emits. So the claim this module makes is the achievable one: a node
 * outside the INFLUENCE SET keeps its coordinate exactly, where the influence
 * set is defined to include whatever an insertion widened. The impossible form
 * is not available here, deliberately, so no later task can reach for it by
 * accident. `test/layout.stability.test.ts` holds the demonstration: a batched
 * one-node insertion into the diamond moves nodes the patch never names.
 *
 * EVERY METRIC IS SCOPED BY THE SET IT IS TAKEN OVER, and this module takes
 * them over the SHARED roster, meaning the ids both results hold. A node that
 * did not exist before has no displacement, and an average taken over only the
 * nodes that MOVED rises as a layout gets more stable, because the small moves
 * drop out of the set and the large ones are what is left to average. A metric
 * that gets worse when the thing it measures gets better is not a regression
 * gate. Additions and removals are reported as their own counts beside it.
 */
import { diffLayout } from './delta.js';
/** The distance between two node centres. */
function displacement(from, to) {
    return Math.hypot(to.x - from.x, to.y - from.y);
}
/** How far a point is from a segment, measuring to the nearer end when it degenerates. */
function pointToSegment(point, start, end) {
    const dx = end.x - start.x;
    const dy = end.y - start.y;
    const square = dx * dx + dy * dy;
    if (square === 0)
        return Math.hypot(point.x - start.x, point.y - start.y);
    const along = ((point.x - start.x) * dx + (point.y - start.y) * dy) / square;
    const clamped = along < 0 ? 0 : along > 1 ? 1 : along;
    return Math.hypot(point.x - (start.x + clamped * dx), point.y - (start.y + clamped * dy));
}
/** How far a point is from a polyline, taken as a curve rather than as its vertices. */
function pointToPolyline(point, line) {
    const first = line[0];
    if (first === undefined)
        return 0;
    if (line.length === 1)
        return Math.hypot(point.x - first.x, point.y - first.y);
    let nearest = Number.POSITIVE_INFINITY;
    for (let index = 1; index < line.length; index += 1) {
        const start = line[index - 1];
        const end = line[index];
        // Unreachable: both indices are inside a list of at least two points.
        if (start === undefined || end === undefined)
            continue;
        const distance = pointToSegment(point, start, end);
        if (distance < nearest)
            nearest = distance;
    }
    return nearest;
}
/** The furthest any vertex of one route is from the other route. */
function directedDistance(from, to) {
    let furthest = 0;
    for (const point of from) {
        const distance = pointToPolyline(point, to);
        if (distance > furthest)
            furthest = distance;
    }
    return furthest;
}
/**
 * How far apart two routes are drawn. See {@link EdgeStability.maxRouteDistance}.
 *
 * An empty polyline measures zero against anything, because there is no
 * distance to a curve that is not there. The router emits both endpoints on
 * every route so this can only arrive in a hand-built result, and the reroute
 * is still counted: it is the distance that has nothing to say, not the diff.
 */
function routeDistance(from, to) {
    if (from.length === 0 || to.length === 0)
        return 0;
    return Math.max(directedDistance(from, to), directedDistance(to, from));
}
/** Interior points of a polyline, which is what a bend is. */
function bendCount(points) {
    return Math.max(0, points.length - 2);
}
/**
 * Ranks and intra-rank order, read back off a result.
 *
 * A `LayoutResult` carries no ranks, so they are derived, and the derivation is
 * exact rather than a guess: `gridPositionStage` gives every node of a row the
 * same centre line and stacks the rows from `y = 0`, so nodes sharing a `y`
 * share a rank and sorting the distinct values gives the rank indices. Within a
 * row, `x` ascending is the order, ties broken by the result's own iteration
 * order so that a hand-built result with two boxes at one `x` still indexes
 * deterministically.
 *
 * Deriving rather than plumbing the real ranks through is what keeps every
 * metric here a function of two results, which is what lets a consumer measure
 * two `layout()` calls with no engine and no pipeline state. The cost is that a
 * position stage that stopped giving a row one centre line would silently
 * change what these two numbers mean, which is a thing for such a stage to
 * declare rather than a thing this module can check.
 */
function rankIndex(result) {
    const rows = new Map();
    for (const [id, node] of result.nodes) {
        const row = rows.get(node.y);
        if (row === undefined)
            rows.set(node.y, [id]);
        else
            row.push(id);
    }
    const rankOf = new Map();
    const orderOf = new Map();
    const centres = [...rows.keys()].sort((left, right) => left - right);
    for (const [rank, centre] of centres.entries()) {
        const row = rows.get(centre) ?? [];
        const sorted = row
            .map((id, arrival) => ({ id, arrival, x: result.nodes.get(id)?.x ?? 0 }))
            .sort((left, right) => left.x - right.x || left.arrival - right.arrival);
        for (const [order, entry] of sorted.entries()) {
            rankOf.set(entry.id, rank);
            orderOf.set(entry.id, order);
        }
    }
    return { rankOf, orderOf };
}
function churn(previous, next, shared) {
    if (shared === 0)
        return { rankChurn: 0, orderChurn: 0 };
    const before = rankIndex(previous);
    const after = rankIndex(next);
    let changedRank = 0;
    // The shared nodes of each previous row, in that row's order, so the pairs
    // below are the pairs that were adjacent in the drawing.
    const rows = new Map();
    for (const [id, rank] of before.rankOf) {
        const now = after.rankOf.get(id);
        if (now === undefined)
            continue;
        if (now !== rank)
            changedRank += 1;
        const row = rows.get(rank);
        if (row === undefined)
            rows.set(rank, [id]);
        else
            row.push(id);
    }
    for (const row of rows.values()) {
        row.sort((left, right) => (before.orderOf.get(left) ?? 0) - (before.orderOf.get(right) ?? 0));
    }
    let pairs = 0;
    let discordant = 0;
    for (const row of rows.values()) {
        for (let index = 1; index < row.length; index += 1) {
            const left = row[index - 1];
            const right = row[index];
            // Unreachable: both indices are inside the row.
            if (left === undefined || right === undefined)
                continue;
            // A pair whose members ended up in different rows has no order left to
            // have kept, and the rank metric has already reported the move.
            if (after.rankOf.get(left) !== after.rankOf.get(right))
                continue;
            pairs += 1;
            if ((after.orderOf.get(left) ?? 0) > (after.orderOf.get(right) ?? 0))
                discordant += 1;
        }
    }
    return {
        rankChurn: changedRank / shared,
        orderChurn: pairs === 0 ? 0 : discordant / pairs,
    };
}
/** The node half of a report, folded out of the delta. */
function nodeStability(delta, shared, rank) {
    let total = 0;
    let furthest = 0;
    for (const move of delta.nodes.moved) {
        const distance = displacement(move.from, move.to);
        total += distance;
        if (distance > furthest)
            furthest = distance;
    }
    const moved = delta.nodes.moved.length;
    return {
        shared,
        added: delta.nodes.added.length,
        removed: delta.nodes.removed.length,
        moved,
        movedFraction: shared === 0 ? 0 : moved / shared,
        meanDisplacement: shared === 0 ? 0 : total / shared,
        maxDisplacement: furthest,
        ...rank,
    };
}
/** The edge half of a report, folded out of the delta. */
function edgeStability(delta, shared) {
    let totalDistance = 0;
    let furthest = 0;
    let totalBendChange = 0;
    let largestBendChange = 0;
    let bent = 0;
    for (const reroute of delta.edges.rerouted) {
        const distance = routeDistance(reroute.from, reroute.to);
        totalDistance += distance;
        if (distance > furthest)
            furthest = distance;
        const change = Math.abs(bendCount(reroute.to) - bendCount(reroute.from));
        totalBendChange += change;
        if (change > largestBendChange)
            largestBendChange = change;
        if (change !== 0)
            bent += 1;
    }
    const rerouted = delta.edges.rerouted.length;
    return {
        shared,
        added: delta.edges.added.length,
        removed: delta.edges.removed.length,
        rerouted,
        reroutedFraction: shared === 0 ? 0 : rerouted / shared,
        meanRouteDistance: shared === 0 ? 0 : totalDistance / shared,
        maxRouteDistance: furthest,
        bendChurn: shared === 0 ? 0 : bent / shared,
        meanBendChange: shared === 0 ? 0 : totalBendChange / shared,
        maxBendChange: largestBendChange,
    };
}
/**
 * How stable the layout between two results was.
 *
 * A pure function over two results and a tolerance, like `diffLayout`, and
 * built on top of it rather than beside it: the delta already answers what
 * moved, what arrived, what left, and which ids are the same edge, at the same
 * epsilon and under the same rules, so a second implementation of those
 * questions here would be a second set of answers to keep agreeing with the
 * first. The metrics are a fold over the delta plus the two rosters, which is
 * also why the numbers a task asserts on are the numbers its consumers see: the
 * thing measured is the thing emitted.
 *
 * The delta is recomputed rather than accepted as an argument, even though the
 * engine has one already. A delta passed in is a cache of two results that can
 * disagree with them, which is the field M3.1 refused on `MovedNode` for the
 * same reason, and the cost of recomputing it is one pass over each result.
 *
 * `options.epsilon` is the same number `diffLayout` takes and means the same
 * thing, so a report is scoped by the tolerance it was measured at: at the
 * default of 0 every difference counts, and at a nonzero one a node that moved
 * under the bar contributes nothing rather than contributing a small distance.
 *
 * @throws {InvalidConfigError} when `epsilon` is not a finite number that is
 * zero or greater.
 */
export function measureStability(previous, next, options) {
    const delta = diffLayout(previous, next, options);
    // What survived, counted off the delta rather than by intersecting the two
    // rosters: everything the previous result held that the delta did not take
    // away is in both. An edge whose endpoints changed is in `removed`, so it
    // drops out here exactly as it should.
    const sharedNodes = previous.nodes.size - delta.nodes.removed.length;
    const sharedEdges = previous.edges.size - delta.edges.removed.length;
    return {
        nodes: nodeStability(delta, sharedNodes, churn(previous, next, sharedNodes)),
        edges: edgeStability(delta, sharedEdges),
    };
}
/**
 * Everything that changed between two results and was not in the influence set.
 *
 * THE CONTRACT, and an empty list is it holding. See the module docstring for
 * what the influence set has to include for this to be satisfiable at all, and
 * why the stronger form ("a node the patch did not name keeps its coordinate")
 * is infeasible rather than merely hard.
 *
 * EXACT, WITH NO TOLERANCE, and that is a decision rather than an omission.
 * `diffLayout` takes an epsilon because a move too small to see is not worth
 * animating; nothing about that reasoning reaches here. A path entitled to keep
 * a coordinate KEEPS it, which is to say copies it, so the result is
 * bit-identical and any difference at all is a coordinate that was recomputed
 * when it should have been kept. Allowing a tolerance would let a fast path
 * quietly recompute the whole drawing and still pass, which is the one thing
 * this assertion exists to catch.
 *
 * IT CHECKS THE EDGES TOO. Node coordinates can be bit-identical while every
 * polyline in the drawing re-routes, which is what an unstable dummy chain
 * produces, so a contract over nodes alone certifies a drawing nobody looked
 * at.
 *
 * Violations come out nodes first and edges after, each group in the delta's
 * own order, which is the next result's iteration order for what arrived and
 * moved and the previous one's for what left.
 */
export function stabilityViolations(previous, next, influence) {
    const delta = diffLayout(previous, next);
    const violations = [];
    for (const node of delta.nodes.added) {
        if (!influence.nodes.has(node.id))
            violations.push({ id: node.id, kind: 'node-added' });
    }
    for (const move of delta.nodes.moved) {
        if (!influence.nodes.has(move.id))
            violations.push({ id: move.id, kind: 'node-moved' });
    }
    for (const id of delta.nodes.removed) {
        if (!influence.nodes.has(id))
            violations.push({ id, kind: 'node-removed' });
    }
    for (const edge of delta.edges.added) {
        if (!influence.edges.has(edge.id))
            violations.push({ id: edge.id, kind: 'edge-added' });
    }
    for (const reroute of delta.edges.rerouted) {
        if (!influence.edges.has(reroute.id))
            violations.push({ id: reroute.id, kind: 'edge-rerouted' });
    }
    for (const id of delta.edges.removed) {
        if (!influence.edges.has(id))
            violations.push({ id, kind: 'edge-removed' });
    }
    return violations;
}
//# sourceMappingURL=stability.js.map