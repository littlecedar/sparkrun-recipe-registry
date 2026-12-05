/**
 * What a relayout could have touched.
 *
 * M3.2 ships the observable and the trivial implementation of it; M3.5 adds the
 * computed one beside it, as {@link influenceRegion}. See {@link InfluenceSet}
 * for the observable and {@link InfluenceRegionInput} for what bounding a patch
 * actually needs.
 */
import { InvalidConfigError } from './errors.js';
/**
 * The trivial influence set: everything on either side of the patch.
 *
 * The honest answer for a relayout that re-runs the whole pipeline, which is
 * what M3.2's does and what it still does whenever it runs a stage at all.
 * M3.9a's fast path does not, and reports an empty set rather than this one,
 * which is exact for the same reason this is: it names what the run that
 * happened was entitled to move, and a run that did not happen was entitled to
 * nothing. Nothing about the patch is consulted,
 * because nothing about this relayout is confined by it: see
 * {@link influenceRegion} for what the patch does bound, and M3.6 onwards for
 * the stages that make the two the same set.
 */
export function wholeRoster(graph, previous) {
    const nodes = new Set();
    for (const node of graph.nodes())
        nodes.add(node.id);
    for (const id of previous.nodes.keys())
        nodes.add(id);
    const edges = new Set();
    for (const edge of graph.edges())
        edges.add(edge.id);
    for (const id of previous.edges.keys())
        edges.add(id);
    return { nodes, edges };
}
/**
 * How far past the ranks a patch touches the region reaches, by default.
 *
 * ONE, and the number is an approximation with a reason rather than a guess.
 * The order stage sweeps barycenters between adjacent layers, so changing which
 * nodes sit in a rank changes the barycenter of every node one rank above and
 * one rank below it, which is where a reordering starts. It does not stop
 * there: the next sweep carries the new order one rank further, and a cold
 * sweep carries it to the end of the drawing, so no finite window is a bound on
 * an UNCONFINED run. The window is a bound on what a CONFINED stage may touch,
 * which is what M3.6 to M3.9 are, and `test/layout.influence.test.ts` measures
 * what a run does outside it. THE ESCAPES M3.5 MEASURED AT 0, 1 AND 2 WERE THE
 * COLD SWEEP DOING EXACTLY THIS, and M3.6's warm start stopped it: what carried
 * a reordering to the end of the drawing was the sweeps being free to reorder a
 * retained rank, and they no longer are. The window itself is unchanged, since
 * it bounds what the patch can REACH and not what a stage chooses to do there.
 */
const DEFAULT_RANK_WINDOW = 1;
/**
 * The rows of the previous drawing, by rank, and how tall each one is on demand.
 *
 * THE ROWS ARE THE INDEX THIS WHOLE COMPUTATION TURNS ON, and it is why the band
 * is read out of `previous.layers` rather than out of `previous.ranks`. Both
 * answer "which nodes are at rank r", and the map answers it by being walked
 * whole: a graph of 4k nodes whose edges span a few ranks each carries about
 * 233k dummies, so a pass over the ranks is a pass over a quarter of a million
 * entries to collect a band of a dozen. Measured on this run, that pass was 87ms
 * of a 90ms region on that graph, which is a bound costing more than the thing it
 * is supposed to make cheap. A layer is already the members of one rank, so the
 * band is a slice, and the roster never gets walked at all.
 *
 * `tallest` is a count rather than a flag because removing one of two equally
 * tall nodes leaves the row exactly as tall as it was, and a region that
 * extended to the bottom of the drawing every time a node left a row would give
 * up the vertical half of its narrowing on the most ordinary patch there is.
 *
 * Heights are computed per row on request and remembered, because a patch asks
 * about the rows it touched and there is no reason to measure the other
 * thousand.
 */
class Rows {
    #previous;
    /** Layer index by rank, which is the lookup `previous` does not carry. */
    #index = new Map();
    /** The ranks the previous drawing had, in the order the layers ran. */
    #ranks = [];
    #heights = new Map();
    constructor(previous) {
        this.#previous = previous;
        for (const [index, members] of previous.layers.entries()) {
            const first = members[0];
            if (first === undefined)
                continue;
            const rank = previous.ranks.get(first);
            if (rank === undefined)
                continue;
            this.#index.set(rank, index);
            this.#ranks.push(rank);
        }
    }
    /** Every rank the previous drawing had, in increasing order. */
    ranks() {
        return this.#ranks;
    }
    /** The members of one row, dummies included, or nothing if there was no row. */
    members(rank) {
        const index = this.#index.get(rank);
        return index === undefined ? undefined : this.#previous.layers[index];
    }
    /** How tall one row was, and how many of its nodes were that tall. */
    height(rank) {
        const known = this.#heights.get(rank);
        if (known !== undefined)
            return known;
        const members = this.members(rank);
        if (members === undefined)
            return undefined;
        let height = 0;
        let tallest = 0;
        for (const id of members) {
            const size = this.#previous.sizes.get(id);
            if (size === undefined)
                continue;
            if (size.height > height) {
                height = size.height;
                tallest = 1;
            }
            else if (size.height === height) {
                tallest += 1;
            }
        }
        const row = { height, tallest };
        this.#heights.set(rank, row);
        return row;
    }
}
/**
 * Checks a rank window the way every other option in this package is checked.
 *
 * Integer as well as finite and not negative, which the separations are not:
 * this one indexes ranks, and half a rank is a window a caller believes in and
 * the arithmetic quietly rounds away.
 *
 * @throws {InvalidConfigError} naming `rankWindow` with `subject: 'option'`.
 */
function requireRankWindow(rankWindow) {
    if (rankWindow === undefined)
        return DEFAULT_RANK_WINDOW;
    if (!Number.isInteger(rankWindow) || rankWindow < 0) {
        throw new InvalidConfigError('rankWindow', rankWindow, 'option');
    }
    return rankWindow;
}
/**
 * The nodes and edges a patch can affect, as a band of ranks around what it
 * touched.
 *
 * ## Why a rank band, and not the nodes the patch names
 *
 * Influence travels three ways in a Sugiyama pipeline and only one of them
 * follows edges. It travels DOWN through successors, because ranking is a
 * longest-path sweep and one added edge pushes a whole subtree; UP through
 * predecessors, because the order stage sweeps both directions; and SIDEWAYS
 * within a rank, because ordering and coordinate assignment are per rank, so a
 * node arriving in a row changes the barycenters, the order and the coordinates
 * of the nodes already there. Nothing in that third direction is reachable from
 * the patch in either of the first two: a node in a completely separate
 * component that happens to share a rank moves, and `layout.influence.test.ts`
 * shows it moving.
 *
 * So a band of ranks is what this computes. It cuts along the grain of the
 * algorithm, where k hops from the patch cuts across it unevenly: every stage
 * here is organised per rank, and a rank is either recomputed or it is not.
 *
 * ## What it is a bound on
 *
 * IT IS A BOUND ON A CONFINED RELAYOUT, WHICH IS NOT WHAT THE ENGINE DOES YET.
 * M3.2's `relayout` re-runs the whole pipeline, and a cold sweep is entitled to
 * reorder a rank the patch never came near, so the honest set for that run is
 * still the whole roster and that is still what `RelayoutResult.influence`
 * reports. This is the other object: what M3.6's warm-started ordering, M3.7b's
 * incremental ranking, M3.8b's anchored coordinates and M3.9's fast paths are
 * allowed to touch, computed before any of them exist so that each is written
 * against a bound rather than against its own opinion of one. The distance
 * between the two is the milestone, and it is a measurement rather than a
 * feeling: `test/layout.influence.test.ts` runs a relayout against this region
 * over a corpus and pins what escapes. Since M3.6 nothing does, on all four
 * patch kinds, which closed the measurement without closing the guarantee.
 *
 * ## What widens it to everything
 *
 * Three things, each because the alternative is a bound that is not one.
 *
 * AN EDGE THAT INVERTS A RANK ORDER. An added edge from a node at rank `r` to
 * one at rank `r` or above forces the target down, and longest-path ranking
 * takes every descendant with it, so the band runs to the bottom of the
 * drawing. An added edge whose target already sits below its source changes no
 * rank at all, which is the ordinary case and stays narrow.
 *
 * A REMOVAL THAT FREES ITS TARGET TO RISE. Longest-path rank is the deepest
 * predecessor plus one, so removing that predecessor lets the target rise, and
 * it can rise all the way to rank 0. If any other predecessor still sits one
 * rank above the target, its rank is pinned and nothing rises.
 *
 * A ROW THAT CHANGES HEIGHT. Rows stack from `y = 0` and a row is as tall as
 * its tallest node, so a taller node arriving, or the only tallest one leaving,
 * moves every row under it. That is the one direction that reaches nodes at
 * ranks the patch cannot otherwise touch, and it is why {@link
 * InfluenceRegionInput.sizes} is an input.
 *
 * ## What it assumes about the stages, which is not the same in both axes
 *
 * THE VERTICAL RULE HOLDS FOR ANY POSITION STAGE IN THIS PACKAGE. Rows stack
 * from `y = 0`, a row is as tall as its tallest node, and rows are `rankSep`
 * apart, which is `rowCentres` in `position.ts` and is shared rather than
 * `gridPositionStage`'s alone: swapping the position stage moves nodes sideways
 * and never up or down, which that module says where the arithmetic lives.
 *
 * THE HORIZONTAL RULE IS `gridPositionStage`'s. It holds because that stage lays
 * each row out independently and centres it on `x = 0`, so a change to which
 * nodes are in a rank moves that rank and no other. A stage that couples `x`
 * ACROSS ranks does not respect that: Brandes-Koepf aligns blocks that span
 * ranks and compacts them together, so one node arriving in one row can pull a
 * block through several, which is further than any band. That stage is
 * implemented here and deliberately not exported, so nothing a caller can
 * select breaks this today, and it is a thing such a stage would have to
 * declare rather than a thing this module can check. It is the same shape of
 * dependency M3.4 recorded for its rank derivation, and M3.8b is the task
 * that owns it. M3.8a is not: it shipped a rigid translation of the WHOLE
 * finished drawing, which moves every node together and so declares nothing
 * about a band.
 *
 * ## What it costs
 *
 * One pass over the ranks of the drawing, one over the members of the rows
 * inside the band, and one over the graph's edges. NOT a pass over the roster,
 * which is the thing worth stating because the roster is where the dummies are:
 * see {@link Rows}. Measured on this run, a batched add-leaf patch cost 2.2ms on
 * a graph of 1k nodes and 4k edges carrying 17k dummies, and 5.9ms on 4k nodes
 * and 16k edges carrying 233k dummies, which is the edge pass rather than the
 * dummies. THAT PASS IS WHAT M3.9 WILL HAVE TO LOOK AT: its budget is one frame
 * on the 10k corpus, and an edge pass is proportional to the drawing where a
 * fast path is supposed to be proportional to the patch. The band's own work
 * already is.
 *
 * ## What it names
 *
 * Ids a caller can see, on BOTH sides of the patch: dummy chain nodes are
 * filtered out, and a removed node is named although only the previous run ever
 * held it. An edge is named when either endpoint is named, and also when the
 * ranks it spans meet the band, which is the case a set built from endpoints
 * alone gets wrong: a long edge from the top of the drawing to the bottom is
 * drawn through every rank between, so a patch in the middle reroutes it while
 * neither of its endpoints moves at all.
 *
 * @throws {InvalidConfigError} when `rankWindow` is not a whole number of ranks
 * that is zero or greater.
 */
export function influenceRegion(input) {
    const { graph, patch, previous, sizes } = input;
    const window = requireRankWindow(input.rankWindow);
    const rows = new Rows(previous);
    /**
     * Whether the previous run had a cycle to break, which is what makes an edge
     * op unboundable.
     *
     * A reversed edge is ranked the other way up, so an edge op that changes the
     * set moves ranks the band cannot bound. THE SET USED TO CHANGE UNDER PATCHES
     * THAT CHANGED NO CYCLE, which is what made this unboundable rather than
     * merely wide: M2.2's greedy pass did it through degree buckets, and the
     * least-squares pass that replaced it at M2.2c does it through the solve,
     * since every height is the balance of every arc around it and an arc whose
     * two heights sit close together changes sides. M3.7a stopped that by seeding
     * the breaker from the previous run.
     *
     * THIS FLAG IS DELIBERATELY UNCHANGED BY THAT, and the reason is a fact about
     * WHEN this function runs rather than about the breaker. A region is computed
     * BEFORE the run it bounds, so the only reversed set available here is the
     * previous one, and whether the patch changed it is not yet knowable. What
     * M3.7a bought is that the answer would now MEAN something: comparing two sets
     * would be a statement about cycle structure rather than about a solve. Doing
     * the comparison needs the region computed after a cheap cycle-breaking pass
     * rather than before it, which is M3.9's budget.
     *
     * M3.7b MEASURED THAT COMPARISON AND DECLINED TO BAIL ON IT, which narrows
     * what the comparison would be worth here. Over 3,598 patches on random cyclic
     * digraphs and 4,000 on random layered ones, a changed reversed set left the
     * ranks already exact on 29.5% and 48.6% of them, so a set that moved is not a set that
     * moved anything. What the rank stage bails on instead is a reading of how far
     * the changed ranks reach, which is the same kind of quantity this band is.
     *
     * On a DAG the reversed set is empty and stays empty, which is the
     * pattern-generator case and the one this region is sharp on.
     */
    const broken = previous.reversedEdges.size > 0;
    const seedNodes = new Set();
    const seedEdges = new Set();
    let top = Number.POSITIVE_INFINITY;
    let bottom = Number.NEGATIVE_INFINITY;
    /** Something the patch touched can rise, so the band runs to the top. */
    let rises = false;
    /** Something the patch touched can fall, so the band runs to the bottom. */
    let falls = false;
    const widen = (rank) => {
        if (rank === undefined)
            return;
        top = Math.min(top, rank);
        bottom = Math.max(bottom, rank);
    };
    /**
     * Where a node sits, or where a node the previous run never saw is going.
     *
     * A new node's rank is the deepest of its predecessors plus one, or 0 when it
     * has none, which is longest-path ranking's own rule read forwards. It gives
     * up when a predecessor is itself new, because then the answer depends on a
     * rank this state cannot name, and giving up here is what widens the band to
     * everything rather than what produces a wrong narrow one.
     */
    const rankOf = (id) => {
        const known = previous.ranks.get(id);
        if (known !== undefined)
            return known;
        if (!graph.hasNode(id))
            return undefined;
        let rank = 0;
        for (const predecessor of graph.predecessors(id)) {
            if (predecessor === id)
                continue;
            const above = previous.ranks.get(predecessor);
            if (above === undefined)
                return undefined;
            rank = Math.max(rank, above + 1);
        }
        return rank;
    };
    /** Whether the row at `rank` can end up a different height than it was. */
    const rowChanges = (rank, arriving, leaving) => {
        if (rank === undefined)
            return true;
        const row = rows.height(rank);
        // A rank the previous drawing had no row for is a row this patch creates,
        // and a new row pushes everything under it down by its whole height.
        if (row === undefined)
            return true;
        if (arriving !== undefined && arriving.height > row.height)
            return true;
        return leaving !== undefined && leaving.height >= row.height && row.tallest === 1;
    };
    for (const op of patch) {
        switch (op.op) {
            case 'add-node': {
                seedNodes.add(op.id);
                const rank = rankOf(op.id);
                widen(rank);
                if (rank === undefined) {
                    rises = true;
                    falls = true;
                }
                else if (rowChanges(rank, sizes.get(op.id))) {
                    falls = true;
                }
                break;
            }
            case 'remove-node': {
                seedNodes.add(op.id);
                const rank = previous.ranks.get(op.id);
                widen(rank);
                if (rowChanges(rank, undefined, previous.sizes.get(op.id)))
                    falls = true;
                break;
            }
            case 'add-edge': {
                seedEdges.add(op.id);
                seedNodes.add(op.source);
                seedNodes.add(op.target);
                const source = rankOf(op.source);
                const target = rankOf(op.target);
                widen(source);
                widen(target);
                // A self loop is never reversed and never spans a rank, so it moves
                // nothing: see `acyclic.ts`, which drops them from the view.
                if (op.source === op.target)
                    break;
                // The target already sits below the source, so the longest-path
                // constraint this edge adds is one the ranking already satisfies, and
                // in a drawing with no reversed edge it cannot have closed a cycle
                // either: a path back from the target would have ranked the source
                // below it.
                if (!broken && source !== undefined && target !== undefined && target > source)
                    break;
                rises = true;
                falls = true;
                break;
            }
            case 'remove-edge': {
                seedEdges.add(op.id);
                seedNodes.add(op.source);
                seedNodes.add(op.target);
                const source = previous.ranks.get(op.source);
                const target = previous.ranks.get(op.target);
                widen(source);
                widen(target);
                if (op.source === op.target)
                    break;
                if (!broken && source !== undefined && target !== undefined) {
                    // Only the predecessor one rank above can have been the one setting
                    // this rank, so a longer edge carried no rank and its removal frees
                    // nothing.
                    if (source !== target - 1)
                        break;
                    if (pinnedFrom(graph, previous, op.target, target))
                        break;
                }
                rises = true;
                falls = true;
                break;
            }
            case 'update-node-attrs': {
                seedNodes.add(op.id);
                const rank = previous.ranks.get(op.id);
                widen(rank);
                // Attributes are what `nodeSize` reads, so an attribute change is a
                // size change until the two sizes say otherwise.
                const before = previous.sizes.get(op.id);
                const after = sizes.get(op.id);
                if (before === undefined || after === undefined) {
                    falls = true;
                }
                else if (before.height !== after.height && rowChanges(rank, after, before)) {
                    falls = true;
                }
                break;
            }
            case 'add-port':
            case 'remove-port': {
                // Ports move where an edge ATTACHES to a node rather than where the
                // node sits, so this names the node and the edges that could reattach
                // and widens no band. `polylineRouteStage` reads no port at all, so
                // today it moves nothing; a caller's own router is who this is for.
                seedNodes.add(op.nodeId);
                if (!graph.hasNode(op.nodeId))
                    break;
                for (const edge of graph.outEdges(op.nodeId))
                    seedEdges.add(edge.id);
                for (const edge of graph.inEdges(op.nodeId))
                    seedEdges.add(edge.id);
                break;
            }
            case 'update-edge-ports': {
                seedEdges.add(op.id);
                break;
            }
            // An edge attribute is read by no stage in this package: sizes come from
            // nodes and routes come from ranks. It names the edge because a caller's
            // own router may read one, and widens no band because moving a node on
            // an edge attribute would be a stage doing something this pipeline has
            // no contract for.
            case 'update-edge-attrs': {
                seedEdges.add(op.id);
                break;
            }
            // Containment is a relation on the graph that no stage in this package
            // reads: ranks come from edges, sizes from attributes, and a parent is
            // neither. So a reparent moves nothing and the exact bound on it is the
            // empty one, which is why this names no node and widens no band. It is
            // written out rather than left to the arm below because M7 is the task
            // that draws parents and children together, and on the day it does this
            // case becomes a wrong narrow bound rather than an exact one.
            case 'update-node-parent':
                break;
            // Graph attributes reach the layout through the config, which is bound
            // to the engine and cannot change under a patch.
            default:
                break;
        }
    }
    if (rises)
        top = Number.NEGATIVE_INFINITY;
    if (falls)
        bottom = Number.POSITIVE_INFINITY;
    const lowest = top - window;
    const deepest = bottom + window;
    const nodes = new Set(seedNodes);
    // A slice of the rows rather than a pass over the roster: see {@link Rows}.
    // The rank list is short (one entry per row of the drawing) and only the rows
    // inside the band are descended into, so the dummies of a rank nothing
    // touched are never looked at.
    for (const rank of rows.ranks()) {
        if (rank < lowest || rank > deepest)
            continue;
        for (const id of rows.members(rank) ?? []) {
            if (!previous.virtualNodes.has(id))
                nodes.add(id);
        }
    }
    // A node the previous run never ranked arrived with this patch or one the
    // engine has not laid out yet, and either way its coordinates are new.
    for (const node of graph.nodes()) {
        if (!previous.ranks.has(node.id))
            nodes.add(node.id);
    }
    const edges = new Set(seedEdges);
    for (const edge of graph.edges()) {
        if (edges.has(edge.id))
            continue;
        if (nodes.has(edge.source) || nodes.has(edge.target)) {
            edges.add(edge.id);
            continue;
        }
        const source = previous.ranks.get(edge.source);
        const target = previous.ranks.get(edge.target);
        if (source === undefined || target === undefined) {
            edges.add(edge.id);
            continue;
        }
        // The ranks the edge is drawn through, which is what a dummy chain
        // occupies and what makes this edge reroute when one of them changes.
        if (Math.min(source, target) <= deepest && Math.max(source, target) >= lowest) {
            edges.add(edge.id);
        }
    }
    return { nodes, edges };
}
/**
 * Whether a node keeps its rank once the edge from `rank - 1` above it goes.
 *
 * Longest-path rank is the deepest predecessor plus one, so one remaining
 * predecessor at that depth is enough to pin it, and the check stops at the
 * first. The node may already be gone, since removing a node emits the removal
 * of its edges first, and a rank nothing holds is a rank nothing can rise from.
 */
function pinnedFrom(graph, previous, target, rank) {
    if (!graph.hasNode(target))
        return true;
    for (const predecessor of graph.predecessors(target)) {
        if (predecessor === target)
            continue;
        if (previous.ranks.get(predecessor) === rank - 1)
            return true;
    }
    return false;
}
//# sourceMappingURL=influence.js.map