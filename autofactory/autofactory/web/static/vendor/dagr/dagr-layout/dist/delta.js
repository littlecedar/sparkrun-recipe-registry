import { DeltaMismatchError, InvalidConfigError } from './errors.js';
/**
 * Whether two numbers differ by more than the tolerance.
 *
 * Phrased as the negation of "within tolerance" rather than as
 * `Math.abs(left - right) > epsilon`, which is the same thing for every pair of
 * real numbers and not the same thing for `NaN`: every comparison against `NaN`
 * is false, so the strict form calls a coordinate that turned into `NaN`
 * unchanged and drops it. The pipeline rejects a `NaN` coordinate long before a
 * result is assembled, so this can only arrive in a hand-built result, and a
 * hand-built result full of `NaN` is exactly the case where a diff reporting
 * nothing is the least helpful answer available.
 */
function differs(left, right, epsilon) {
    return !(Math.abs(left - right) <= epsilon);
}
/** Whether a node's box moved or resized past the tolerance. */
function boxDiffers(left, right, epsilon) {
    return (differs(left.x, right.x, epsilon) ||
        differs(left.y, right.y, epsilon) ||
        differs(left.width, right.width, epsilon) ||
        differs(left.height, right.height, epsilon));
}
/**
 * Whether a route changed past the tolerance.
 *
 * A different number of points is a different route whatever the tolerance
 * says, and no per-point comparison would catch it: a bend appearing is the
 * observable half of a long edge gaining a rank to cross, and the points on
 * either side of the new one can sit exactly where they were.
 */
function routeDiffers(left, right, epsilon) {
    if (left.length !== right.length)
        return true;
    for (const [index, point] of left.entries()) {
        const other = right[index];
        // Unreachable: the lengths are equal, so the index is in both.
        if (other === undefined)
            return true;
        if (differs(point.x, other.x, epsilon) || differs(point.y, other.y, epsilon))
            return true;
    }
    return false;
}
/** The four numbers of a node's box, without its id. */
function geometryOf(node) {
    return { x: node.x, y: node.y, width: node.width, height: node.height };
}
/**
 * The same rule the config enforces, for the one number this module takes.
 *
 * Exported inside the package rather than kept private because M3.2's engine
 * takes the same number on its own options and has to refuse it by the same
 * rule, at construction rather than on the first relayout. One rule, one place,
 * one error.
 */
export function requireEpsilon(epsilon) {
    if (epsilon === undefined)
        return 0;
    if (typeof epsilon !== 'number' || !Number.isFinite(epsilon) || epsilon < 0) {
        throw new InvalidConfigError('epsilon', epsilon, 'option');
    }
    return epsilon;
}
/**
 * What changed between two layout results.
 *
 * A pure function over two results and a number: no engine, no graph, no
 * incremental algorithm, and nothing retained between calls. That is why this
 * is the first task of M3 rather than a consequence of one of the later ones.
 * Every incremental stage after it is judged by the delta it emits, and this is
 * the thing that emits it, so the shape has to exist before the algorithms that
 * are measured against it. See {@link LayoutDelta} for the shape and
 * {@link LayoutDiffOptions} for what the tolerance means.
 *
 * ORDER IS PART OF THE CONTRACT, because "deterministic" and "in an order you
 * can rely on" are different promises and only the second one lets a consumer
 * commit a golden file. `added` and `moved` come out in the NEXT result's
 * iteration order and `removed` in the PREVIOUS one's, which for both is graph
 * insertion order, because that is the order a `LayoutResult`'s maps iterate
 * in. Each group is the order of the result it came from, which is the only
 * order available to it: an id in `removed` has no place in the next result at
 * all.
 *
 * AN EDGE THAT CHANGED ENDPOINTS IS A REMOVAL AND AN ADDITION, listed in both
 * groups under the one id, rather than a reroute. Nothing in `@prnt/dagr-graph`
 * rebinds an edge's ends, but an edge id is the caller's own string and two
 * runs need not be of the same graph: a patch that removed `e1` from `a` to `b`
 * and added `e1` from `a` to `c` produces exactly this, and reporting it as a
 * reroute would leave a consumer holding the old endpoints under the new
 * polyline, drawing an edge that agrees with no graph. Node identity has no
 * matching case, since a node is an id and nothing else.
 *
 * Cost is one pass over each result, so O(nodes + edges) with a map lookup per
 * entry and no allocation for anything unchanged.
 *
 * @throws {InvalidConfigError} when `epsilon` is not a finite number that is
 * zero or greater.
 */
export function diffLayout(previous, next, options) {
    const epsilon = requireEpsilon(options?.epsilon);
    const addedNodes = [];
    const movedNodes = [];
    for (const [id, node] of next.nodes) {
        const before = previous.nodes.get(id);
        if (before === undefined) {
            addedNodes.push(node);
            continue;
        }
        if (boxDiffers(before, node, epsilon)) {
            movedNodes.push({ id, from: geometryOf(before), to: geometryOf(node) });
        }
    }
    const removedNodes = [];
    for (const id of previous.nodes.keys()) {
        if (!next.nodes.has(id))
            removedNodes.push(id);
    }
    const addedEdges = [];
    const reroutedEdges = [];
    // The ids that are in both results but are not the same edge, collected on
    // the way past so the removal pass below can list them without asking the
    // endpoint question a second time.
    const rebound = new Set();
    for (const [id, edge] of next.edges) {
        const before = previous.edges.get(id);
        if (before === undefined) {
            addedEdges.push(edge);
            continue;
        }
        if (before.source !== edge.source || before.target !== edge.target) {
            rebound.add(id);
            addedEdges.push(edge);
            continue;
        }
        if (routeDiffers(before.points, edge.points, epsilon)) {
            reroutedEdges.push({ id, from: before.points, to: edge.points });
        }
    }
    const removedEdges = [];
    for (const id of previous.edges.keys()) {
        if (!next.edges.has(id) || rebound.has(id))
            removedEdges.push(id);
    }
    const bounds = boundsChange(previous.bounds, next.bounds, epsilon);
    return {
        nodes: { added: addedNodes, removed: removedNodes, moved: movedNodes },
        edges: { added: addedEdges, removed: removedEdges, rerouted: reroutedEdges },
        bounds,
    };
}
/** The bounds before and after, or `undefined` when they agree within epsilon. */
function boundsChange(previous, next, epsilon) {
    const changed = differs(previous.x, next.x, epsilon) ||
        differs(previous.y, next.y, epsilon) ||
        differs(previous.width, next.width, epsilon) ||
        differs(previous.height, next.height, epsilon);
    return changed ? { from: previous, to: next } : undefined;
}
/**
 * Whether a delta says anything happened.
 *
 * One function rather than six comparisons at each call site, because "is there
 * anything to do" is the first question every consumer asks and the seventh
 * field this type grows is the one a hand-written check forgets.
 */
export function isEmptyDelta(delta) {
    return (delta.nodes.added.length === 0 &&
        delta.nodes.removed.length === 0 &&
        delta.nodes.moved.length === 0 &&
        delta.edges.added.length === 0 &&
        delta.edges.removed.length === 0 &&
        delta.edges.rerouted.length === 0 &&
        delta.bounds === undefined);
}
/**
 * The result a delta describes, from the result it was computed against.
 *
 * `applyDelta(previous, diffLayout(previous, next))` holds every node, edge and
 * bound of `next`, exactly at `epsilon: 0` and to within epsilon otherwise.
 * That round trip is what the delta MEANS, and it lives here as executable code
 * rather than only as a paragraph because a consumer that applies deltas
 * differently from this function has a bug the delta type cannot catch. M4.7a's
 * renderer applies them to a scene rather than to a result and cannot call
 * this; what it can do is be checked against it.
 *
 * ITERATION ORDER IS THE ONE THING IT DOES NOT REPRODUCE. The returned maps
 * hold what survived in the previous result's order, with what was added
 * appended, because that is the only order available from a previous result and
 * a delta: the next result's insertion order is not in either of them. Nothing
 * in this package's contract rests on it (`bounds` is a hull and a renderer
 * keyed by id does not care), and a consumer that needs the graph's insertion
 * order has the graph.
 *
 * A new result rather than a mutation, so the previous one stays usable, which
 * is what a caller retaining a reported-geometry snapshot needs: the snapshot
 * it had is still the snapshot it had.
 *
 * `from` is NOT checked against what the result currently holds, only presence
 * is. The two disagree legitimately whenever a delta was computed with a
 * nonzero epsilon against reported geometry, and this function's job is to
 * reach `to` rather than to relitigate where the caller thought it was.
 *
 * @throws {DeltaMismatchError} when the delta names something the result does
 * not hold, or adds something it already does.
 */
export function applyDelta(previous, delta) {
    const nodes = new Map(previous.nodes);
    for (const id of delta.nodes.removed) {
        if (!nodes.delete(id)) {
            throw new DeltaMismatchError(id, 'is removed by this delta but the result does not hold it');
        }
    }
    for (const move of delta.nodes.moved) {
        if (!nodes.has(move.id)) {
            throw new DeltaMismatchError(move.id, 'is moved by this delta but the result does not hold it');
        }
        nodes.set(move.id, { id: move.id, ...move.to });
    }
    for (const node of delta.nodes.added) {
        if (nodes.has(node.id)) {
            throw new DeltaMismatchError(node.id, 'is added by this delta but the result already holds it');
        }
        nodes.set(node.id, node);
    }
    // Removals before additions, because an edge that changed endpoints is in
    // both groups under one id and the delta means "that edge went, this one
    // arrived" rather than "this id was touched twice".
    const edges = new Map(previous.edges);
    for (const id of delta.edges.removed) {
        if (!edges.delete(id)) {
            throw new DeltaMismatchError(id, 'is removed by this delta but the result does not hold it');
        }
    }
    for (const reroute of delta.edges.rerouted) {
        const before = edges.get(reroute.id);
        if (before === undefined) {
            throw new DeltaMismatchError(reroute.id, 'is rerouted by this delta but the result does not hold it');
        }
        edges.set(reroute.id, { ...before, points: reroute.to });
    }
    for (const edge of delta.edges.added) {
        if (edges.has(edge.id)) {
            throw new DeltaMismatchError(edge.id, 'is added by this delta but the result already holds it');
        }
        edges.set(edge.id, edge);
    }
    return { nodes, edges, bounds: delta.bounds?.to ?? previous.bounds };
}
//# sourceMappingURL=delta.js.map