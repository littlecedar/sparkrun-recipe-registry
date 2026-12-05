/**
 * The layout engine: stages and config bound once, then run over as many graphs
 * as you like, here or in a worker.
 */
import { isAuthored, keepsItsSeed } from './authorship.js';
import { resolveConfig } from './config.js';
import { applyDelta, diffLayout, requireEpsilon } from './delta.js';
import { DagrLayoutError, EngineStateError, WorkerTransportError } from './errors.js';
import { influenceRegion, wholeRoster } from './influence.js';
import { movesNothing, sameSizes } from './inert.js';
import { prepare, runPipeline, runPlaced } from './pipeline.js';
import { defaultStages } from './stages.js';
import { decodeFailure, decodeResult, encodeRun, isLayoutMessage } from './wire.js';
/**
 * Request ids, counted once for the whole module rather than once per engine.
 *
 * Module scope is the only scope in which this is correct, because it is the
 * only one two engines can share, and sharing a port is a case this protocol
 * invites rather than tolerates. Two engines that each counted from 1 would
 * hand out the same id for their first run, both listeners would match the
 * first answer, and the loser would decode the winner's numbers against its own
 * ids: with equal node and edge counts that is a wrong layout and NO error,
 * which is the failure this whole file checks lengths to avoid. Counting here
 * costs nothing and makes the ids disjoint by construction.
 */
let nextRequest = 1;
/**
 * What a full relayout ran, in pipeline order, and what a skipped one did.
 *
 * Frozen and shared rather than built per relayout, because they are constants
 * and `RelayoutResult.ran` is `readonly`.
 */
const EVERY_STAGE = Object.freeze([
    'rank',
    'order',
    'position',
    'route',
]);
const PLACED_STAGES = Object.freeze(['position', 'route']);
const NO_STAGE = Object.freeze([]);
/**
 * The influence set of a relayout that ran no stage, which is empty and is
 * EXACT rather than conservative: nothing ran, so nothing was entitled to move.
 *
 * The first time either of `RelayoutResult`'s two sets is narrower than the
 * roster, and the narrowing `InfluenceSet`'s own docstring predicted would
 * arrive with this milestone. Built fresh per call rather than shared, on the
 * same argument {@link wholeRoster} builds fresh sets: the field is a
 * `ReadonlySet` to the type system and an ordinary `Set` at runtime, and one
 * shared instance would let one caller's mistake reach every other caller's
 * answer.
 */
const nothingMoved = () => ({ nodes: new Set(), edges: new Set() });
/**
 * The delta of a relayout that changed nothing.
 *
 * Built rather than diffed: `diffLayout(previous, previous)` walks both rosters
 * to produce this, which is the pass the fast path exists to avoid, and it
 * would be walking a result against itself to learn what this file already
 * knows.
 */
const noChange = () => ({
    nodes: { added: [], removed: [], moved: [] },
    edges: { added: [], removed: [], rerouted: [] },
    bounds: undefined,
});
/**
 * What the engine retains from a run, which is that run and not the one before.
 *
 * A REBUILT RECORD RATHER THAN THE ROUTED ONE, and the difference is a leak. The
 * warm-start channel is a field on the record every stage reads, so the runner
 * carries it forward and a `RoutedState` holds the `previous` its own run was
 * given. Retaining that whole record and feeding it back in as the next warm
 * start puts one full pipeline state on the front of the last on every single
 * relayout: twenty edits retained twenty runs, each with its own `sizes`,
 * `ranks`, `layers`, `positions` and `routes`. That grows with PATCH HISTORY
 * rather than with the live graph, which is exactly what this milestone says
 * retained state must never do, and it is invisible to any assertion that looks
 * only at the newest link, which is why the first version of this file shipped
 * it and the review of the merged tree is what caught it.
 *
 * Written out field by field rather than by rest destructuring because the rule
 * in this repo's lint config refuses the unused bindings that pattern needs. It
 * cannot drift for it: {@link PreviousLayout} is an `Omit` of the record this
 * reads, so a field added to `RoutedState` widens the return type and stops this
 * function compiling until it is carried too.
 */
function warmStartOf(routed) {
    return {
        sizes: routed.sizes,
        ranks: routed.ranks,
        reversedEdges: routed.reversedEdges,
        virtualNodes: routed.virtualNodes,
        virtualChains: routed.virtualChains,
        layers: routed.layers,
        positions: routed.positions,
        routes: routed.routes,
    };
}
/**
 * Checks that a patch describes the graph the engine is holding.
 *
 * `relayout` does not APPLY a patch, and this is what keeps that decision from
 * being a silent trap. The caller's graph is already mutated: `Graph.subscribe`
 * hands a listener one patch per mutating call, after that call is committed, so
 * `graph.subscribe((patch) => engine.relayout(patch))` is the whole adoption and
 * the patch it delivers is a description rather than an instruction. A caller
 * expecting the other contract hands over a patch nothing has applied, and
 * without this check the engine relays out an unchanged graph, hands back an
 * empty delta, and draws the same picture forever.
 *
 * Only the ops that make a checkable claim are checked, and only against what
 * the patch says the graph should now show: the four with a presence question,
 * plus `update-node-parent`, which has no presence question and does say where
 * a node now sits. Attribute updates and port moves have nothing to check
 * against a graph that holds them either way, and checking them would mean the
 * engine re-deriving what the caller's own mutation did.
 *
 * LAST OP WINS, because a patch is an ordered list and its ops can cancel: a
 * caller who concatenates a frame's worth of patches into one call, or wraps the
 * frame in `graph.batch`, may well have added and removed the same node inside
 * it, and the graph shows the net effect.
 * Cost is one pass over the patch, which is proportional to the edit rather than
 * to the graph.
 *
 * @throws {EngineStateError} at the first op the graph disagrees with.
 */
function checkPatchApplied(graph, patch) {
    const nodes = new Map();
    const edges = new Map();
    const parents = new Map();
    for (const op of patch) {
        switch (op.op) {
            case 'add-node':
                nodes.set(op.id, true);
                parents.set(op.id, op.parent);
                break;
            case 'remove-node':
                nodes.set(op.id, false);
                break;
            case 'add-edge':
                edges.set(op.id, true);
                break;
            case 'remove-edge':
                edges.set(op.id, false);
                break;
            // A reparent has no presence question and does make a claim, so it is
            // checked on the claim it makes. Without this arm a patch of nothing but
            // reparents is the one edit a caller can hand over unapplied and hear
            // nothing about, which is the mistake this whole function exists for.
            // Nothing here reads containment for the layout: see `influence.ts`.
            case 'update-node-parent':
                parents.set(op.id, op.after);
                break;
            default:
                break;
        }
    }
    for (const [id, expected] of nodes) {
        if (graph.hasNode(id) !== expected)
            throw mismatch('node', id, expected);
    }
    for (const [id, expected] of edges) {
        if (graph.hasEdge(id) !== expected)
            throw mismatch('edge', id, expected);
    }
    for (const [id, expected] of parents) {
        // A node the patch ends by removing has no parent left to check, and the
        // presence pass above has already had the last word on it.
        if (nodes.get(id) === false)
            continue;
        const actual = graph.getNode(id)?.parent;
        if (actual !== expected)
            throw parentMismatch(id, expected, actual);
    }
}
/** The message the containment half of the patch check raises. */
function parentMismatch(id, expected, actual) {
    const where = (parent) => parent === undefined ? 'no parent' : `parent "${parent}"`;
    return new EngineStateError(`the patch gives node "${id}" ${where(expected)} and the graph shows ${where(actual)}. ` +
        'relayout describes an edit you have already made to your own graph rather than ' +
        'applying one, so apply the patch before handing it over');
}
/** The one message both presence halves of the patch check raise. */
function mismatch(kind, id, expected) {
    const verb = expected ? 'adds' : 'removes';
    const state = expected ? 'does not hold it' : 'still holds it';
    return new EngineStateError(`the patch ${verb} ${kind} "${id}" and the graph ${state}. ` +
        'relayout describes an edit you have already made to your own graph rather than ' +
        'applying one, so apply the patch before handing it over');
}
/**
 * Builds a layout engine over a stage set and a config.
 *
 * The object exists to bind the three things that must not disagree between one
 * run and the next: the stages, the config, and (from M3.2) the state a warm
 * start reads. `layout()` is still there for the one-shot case and is sugar
 * over the same runner.
 *
 * Binding buys two things immediately, before any of M3 arrives. The config is
 * resolved HERE rather than on each run, so an unusable separation is refused
 * where it was named, at construction, rather than on whichever later run
 * happened to be the first; and the `nodeSize` callback stays on this side of
 * any worker boundary, which is what lets a run cross one at all. See
 * `wire.ts`.
 *
 * @throws {InvalidConfigError} when a separation or a size in `config`, or
 * `epsilon`, is not a finite number that is zero or greater. Sizes from the
 * `nodeSize` callback are a per-run matter and are still reported by the run
 * that asked for them.
 */
export function createLayout(options = {}) {
    const config = resolveConfig(options.config);
    const nodeSize = options.config?.nodeSize;
    const epsilon = requireEpsilon(options.epsilon);
    const { stages, worker } = options;
    /**
     * Whether every stage this engine runs is one this package wrote.
     *
     * The precondition of every fast path, and it is a precondition about
     * CORRECTNESS rather than about scope. A skip rests on "no stage reads a
     * port", which is a fact about the stages in `stages.ts` and not a rule the
     * pipeline imposes: a stage is handed the whole `PreparedState`, so a
     * caller's own router may read the ports `influence.ts` says it is there for.
     * Taking a skip against such a stage returns a WRONG DRAWING and says
     * nothing, which is a worse failure than any other in this file, so the
     * question is asked rather than assumed. See `authorship.ts`, including for
     * why it is conservative and what would make it exact.
     *
     * Read once, because `stages` is bound for the life of the engine the way
     * everything else here is.
     */
    const ownStages = (stages?.rank === undefined || isAuthored(stages.rank)) &&
        (stages?.order === undefined || isAuthored(stages.order)) &&
        (stages?.position === undefined || isAuthored(stages.position)) &&
        (stages?.route === undefined || isAuthored(stages.route));
    const rankKeepsItsSeed = keepsItsSeed(stages?.rank ?? defaultStages.rank);
    /**
     * What the engine retains between runs, which is what M3.2 built it for.
     *
     * Three separate things rather than one record, because they are retained for
     * three different reasons and are not always all present. `held` is the graph
     * a relayout re-runs, kept by reference and never mutated here. `warm` is the
     * previous run's pipeline state, absent after a run that happened in a worker
     * because that is where it stayed, and dropped by `forget` whenever the graph
     * may have moved past it. `reported` is the geometry the caller was
     * last told about, which is what a delta is measured against and is NOT the
     * same object as the last computed result once `epsilon` is nonzero.
     *
     * All three are proportional to the live graph and never to patch history:
     * every relayout rebuilds them whole from the run it just did, which is what
     * makes a removed node's entry impossible to leak rather than merely unlikely.
     * That is a property of {@link warmStartOf} rather than a free consequence of
     * rebuilding, and the first version of this file did not have it. The
     * incremental implementations from M3.5 on will not have it for free either,
     * and M3.10's churn sequence is written to catch it when they do not.
     */
    let held;
    let warm;
    let reported;
    /**
     * The sizes the last run measured for the CALLER'S nodes, which is what
     * M3.9's fast path compares a fresh measurement against.
     *
     * A fourth retained thing rather than a read of `warm.sizes`, and the reason
     * is that the two maps are not the same map. `warm` carries the PIPELINE's
     * sizes, which the rank stage extends with one entry per dummy as it splits
     * long edges: on the 10k corpus that is 174k entries beside the 10k a caller
     * has, so comparing a fresh `prepare` against it answers no on the count
     * alone and the fast path would never fire on any graph with a long edge in
     * it. These are `prepare`'s own, before any stage saw them.
     *
     * Absent for the same reasons `warm` is absent and at exactly the same
     * moments: the last run happened in a worker, so it left nothing on this
     * side, or `forget` dropped both. See {@link unchanged} for why that is the condition the fast path
     * needs rather than an inconvenience it works around.
     */
    let measured;
    let disposed = false;
    /** The runs waiting on an answer, by request id. */
    const pending = new Map();
    let listening = false;
    const receive = (event) => {
        const message = event.data;
        // Not ours, or a request rather than an answer: another engine may be
        // serving layout on this very port.
        if (!isLayoutMessage(message) || message.dagr === 'layout-run')
            return;
        const waiting = pending.get(message.id);
        if (waiting === undefined)
            return;
        pending.delete(message.id);
        try {
            if (message.dagr === 'layout-result') {
                waiting.resolve(decodeResult(message, waiting.snapshot));
            }
            else {
                waiting.reject(decodeFailure(message));
            }
        }
        catch (error) {
            // A malformed answer. The run is the caller's, so the refusal is theirs
            // to see rather than this listener's to swallow, and it arrives as this
            // family's own member: `isLayoutMessage` checks a tag and not a shape, so
            // an answer wearing the right tag with the wrong contents reaches the
            // decoder and fails there in whatever way it fails. Wrapping is what
            // keeps that a `WorkerTransportError` rather than a bare `TypeError`
            // about a property of undefined, which would say nothing about where the
            // run went wrong. Members of the family that arrive as themselves, which
            // is what `decodeResult` raises for a length that disagrees, pass through.
            waiting.reject(error instanceof DagrLayoutError
                ? error
                : new WorkerTransportError(`the answer to run ${String(message.id)} carried the right tag and could not be ` +
                    `read: ${error instanceof Error ? error.message : String(error)}`));
        }
        idle();
    };
    /**
     * The listener is attached while runs are in flight and not otherwise, which
     * is what lets an engine share a port it does not own without leaving
     * anything behind on it. Nothing can arrive for us while nothing is pending,
     * so nothing is missed.
     */
    const listen = (port) => {
        if (listening)
            return;
        listening = true;
        port.addEventListener('message', receive);
        // A `MessagePort` queues everything until this is called; a `Worker` has no
        // such method. Calling it twice is harmless, which is why re-attaching is.
        port.start?.();
    };
    const idle = () => {
        if (!listening || pending.size > 0 || worker === undefined)
            return;
        listening = false;
        worker.removeEventListener('message', receive);
    };
    /** Refuses every entry point once the engine has been disposed. */
    const requireLive = () => {
        if (disposed)
            throw new EngineStateError('this engine has been disposed');
    };
    /**
     * A run on this thread, retaining what it leaves behind.
     *
     * `previous` is the warm start, which only a relayout has: `run` lays out
     * whatever graph it is handed and that need not be the graph the last run saw,
     * so seeding it from the previous state would seed one graph's ordering from
     * another graph's.
     */
    const runPrepared = (graph, prepared) => retain(graph, prepared, runPipeline(prepared, stages));
    const retain = (graph, prepared, { result, routed }) => {
        held = graph;
        warm = warmStartOf(routed);
        measured = prepared.sizes;
        return result;
    };
    /**
     * The run a relayout that {@link unchanged} declined needs, and the stages it
     * ran.
     *
     * M3.9b's first fast path that does work. A patch that passes `movesNothing`
     * and still reached here changed sizes and nothing else, and neither a rank
     * stage nor an order stage in this package reads a size. Not reading them is
     * not enough: a full run would also have to land where the held state is.
     * The rank stage has to be one that {@link keepsItsSeed}, and every order
     * stage here does, since its warm start holds every pair of a cohort and with
     * the roster unchanged every layer is one whole cohort. Then position and
     * route run over the held state, and the answer is the full path's answer,
     * which `layout.fastpath.test.ts` checks against an engine that cannot skip.
     * Plus the two conditions of {@link unchanged}: this package's stages, and a
     * held state that came from a run on this thread. A worker-backed
     * `relayoutAsync` never takes it: the run goes to the worker.
     */
    const runChanged = (graph, patch, prepared) => {
        if (ownStages && rankKeepsItsSeed && warm !== undefined && movesNothing(patch)) {
            return { next: retain(graph, prepared, runPlaced(prepared, warm, stages)), ran: PLACED_STAGES };
        }
        return { next: runPrepared(graph, prepared), ran: EVERY_STAGE };
    };
    /**
     * Drops the retained pipeline state, for a call that leaves the held graph
     * ahead of it: a run or relayout that threw, or one posted to the worker and
     * not yet settled. The resize path reuses that state's ranks and layers as
     * the held graph's, so once the graph has moved past it, it has to go.
     */
    const forget = () => {
        warm = undefined;
        measured = undefined;
    };
    /** A relayout served on this thread. */
    const relayoutHere = (patch) => {
        try {
            const { graph, previous } = forRelayout(patch);
            const prepared = prepare(graph, config, nodeSize, warm);
            const skipped = unchanged(patch, previous, prepared.sizes);
            if (skipped !== undefined)
                return skipped;
            const region = regionFor(graph, patch, previous, prepared.sizes);
            const { next, ran } = runChanged(graph, patch, prepared);
            return report(graph, next, region, ran);
        }
        catch (error) {
            forget();
            throw error;
        }
    };
    const runHere = (graph, previous) => runPrepared(graph, prepare(graph, config, nodeSize, previous));
    /**
     * The band this patch is bounded to, or the whole roster when it cannot be
     * bounded at all.
     *
     * READ BEFORE THE RUN, in both entry points, and in the asynchronous one that
     * means before the await as well. The band is built out of the ranks of the
     * run BEFORE this patch, and `runPrepared` replaces them, so a region computed
     * afterwards would be a region computed against the answer. That is the
     * opposite of the M3.2 rule about `reported`, which is read as late as
     * possible because it is bookkeeping about what the caller was last told; this
     * is a prediction, and a prediction read after the fact is a measurement.
     *
     * No retained pipeline state means no ranks, which is the state an engine is
     * in after a run served by a worker, or after `forget`. The honest answer there is the whole
     * roster, and it is the same answer that engine's warm start gives.
     */
    const regionFor = (graph, patch, previous, sizes) => warm === undefined
        ? wholeRoster(graph, previous)
        : influenceRegion({ graph, patch, previous: warm, sizes });
    /**
     * The answer to a relayout that needs no run, or `undefined` when it needs
     * one.
     *
     * M3.9's first fast path, and the whole of it. A patch that changes nothing
     * the pipeline reads leaves the drawing where it was, so the answer is the
     * geometry the caller is already holding, an empty delta, and the two sets
     * empty because no stage ran and nothing was entitled to move. See
     * `inert.ts` for what "nothing the pipeline reads" is a claim about.
     *
     * ## The three conditions, and the one that is not obvious
     *
     * `ownStages` is correctness: see above. The op check and the size check are
     * the two halves of the claim itself: see `inert.ts`.
     *
     * A RUN ON THIS THREAD IS REQUIRED, which is what `measured` being present
     * means and what `warm` being present means at the same moments. It is
     * required because its absence means this side holds no state it can vouch
     * for. Usually the run this engine is holding a drawing from happened in a
     * WORKER (the rest of the cases are `forget`'s), and the stages over there are
     * not this side's to know: "the stages are this side's, and the config is
     * not" is `serveLayout`'s protocol in one sentence. So a drawing that came
     * back across the wire was made by stages `ownStages` says nothing about, and
     * a skip against it would be the same silent wrong answer a caller's own
     * stage would produce. It costs the case M3.9b's entry names, an attribute
     * edit that should never leave the calling thread at all, in exactly one
     * arrangement: a worker-backed engine whose last run was `runAsync`. One that
     * has run here since keeps the fast path, patch and all, and never posts.
     * Carrying the stage identity across is the session's to do, with the rest of
     * the protocol.
     *
     * ## What it does not do
     *
     * IT DOES NOT TOUCH THE RETAINED STATE. `held` is already this graph, `warm`
     * is the state of the last run that happened and is still what the next real
     * relayout should warm-start from, and `reported` is what the caller holds
     * and has not moved. So an inert relayout is invisible to the one after it,
     * which is the property `layout.fastpath.test.ts` pins against a second
     * engine that never saw one.
     *
     * IT DOES NOT COMPUTE A REGION, and that is the saving that makes this
     * proportional to something small. `influenceRegion` costs a pass over the
     * graph's edges, 2.2ms on 1k nodes and 5.9ms on 4k when M3.5 measured it, and
     * that module names the pass as the thing this milestone would have to look
     * at. A run that skips every stage needs no bound on what a stage may touch:
     * the exact region is the empty one and this is the first patch kind that has
     * one.
     */
    const unchanged = (patch, previous, sizes) => {
        if (!ownStages || measured === undefined)
            return undefined;
        if (!movesNothing(patch))
            return undefined;
        // The fresh sizes are equal to the retained ones, so they are dropped
        // rather than kept: retaining them would replace one map with a second
        // holding the same numbers, on every inert patch.
        if (!sameSizes(measured, sizes))
            return undefined;
        return {
            result: previous,
            delta: noChange(),
            influence: nothingMoved(),
            region: nothingMoved(),
            ran: NO_STAGE,
        };
    };
    /**
     * The graph a relayout re-runs and the geometry it starts from, or the
     * refusal to do one.
     *
     * It hands back the reported geometry as well as the graph because the region
     * needs one to fall back to when the engine retained no pipeline state, and
     * reading `reported` again at that point would be reading a `let` the compiler
     * has already forgotten this check narrowed.
     */
    const forRelayout = (patch) => {
        requireLive();
        if (held === undefined || reported === undefined) {
            throw new EngineStateError('relayout was called before this engine ran, so there is no previous layout to ' +
                'compute a delta against. Call run or runAsync first');
        }
        checkPatchApplied(held, patch);
        return { graph: held, previous: reported };
    };
    /**
     * The five fields a relayout answers with, from the run it just did, given
     * the region computed before it.
     *
     * The reported geometry is the previous reported geometry with this delta
     * applied, which at `epsilon` 0 is the new result itself: nothing was withheld,
     * so rebuilding an equal map in a different iteration order would be work
     * spent making the common case worse.
     *
     * `reported` IS READ HERE rather than captured before the run, and that is
     * about the one case where the two differ: `relayoutAsync` has an await
     * between the check and this, and the protocol lets runs overlap, so another
     * one may have settled inside it. Diffing against the geometry that was
     * current when this relayout STARTED would hand the caller a delta that does
     * not apply to what they are holding, which is the one promise this whole
     * design rests on. Overlapping a stale run with a fresh one still gives an odd
     * ANSWER, because the worker laid out the graph as it was when the run was
     * sent; what it does not give is an inconsistent one.
     */
    const report = (graph, next, region, ran) => {
        const previous = reported;
        if (previous === undefined) {
            throw new EngineStateError('this engine was reset while a relayout was in flight');
        }
        const delta = diffLayout(previous, next, { epsilon });
        reported = epsilon === 0 ? next : applyDelta(previous, delta);
        return {
            result: reported,
            delta,
            influence: wholeRoster(graph, previous),
            region,
            ran,
        };
    };
    /**
     * A run in the bound worker, retaining what a run over there leaves behind on
     * this side, which is the graph and nothing else.
     *
     * The warm-start state stayed in the worker, so this engine holds none after
     * one of these and the next `relayout` served here is cold. In M3.2 that is a
     * distinction without a consequence, because no stage reads that state yet;
     * see {@link LayoutEngine.relayoutAsync} for whose problem it becomes.
     *
     * Runs may overlap, so what an engine ends up holding belongs to whichever run
     * SETTLED last rather than to whichever was sent last. That is the answer the
     * caller most recently received, and therefore the one the next delta should
     * be measured against.
     */
    const runThere = async (graph, prepared, port) => {
        const request = nextRequest;
        nextRequest += 1;
        // Prepared, and so measured, on this thread: see `wire.ts` for why that
        // is the point rather than a step on the way to posting. The caller does
        // the preparing since M3.5, because the sizes it produces are also what the
        // region reads, and measuring every node twice per relayout to answer one
        // question about row heights would be a strange way to pay for a bound.
        const { message, transfer } = encodeRun(request, prepared);
        // The ids as they were at the moment of the send. `encodeRun` built them
        // already, so the snapshot is those same arrays rather than a second walk.
        const { nodes, edges, sources, targets } = message;
        const answer = new Promise((resolve, reject) => {
            pending.set(request, { snapshot: { nodes, edges, sources, targets }, resolve, reject });
        });
        listen(port);
        try {
            port.postMessage(message, transfer);
        }
        catch (error) {
            // A port that refuses the message never answers it, so the entry it
            // would have been matched against has to go with it. Nothing this
            // package puts in a message can be refused (ids are strings, the rest
            // is numbers), so a throw here is the port object itself objecting.
            //
            // A CLOSED PORT AND A TERMINATED WORKER DO NOT COME THROUGH HERE:
            // posting to either is a silent no-op in both runtimes, not a throw. So
            // that run stays pending, which is the same outcome as a worker that is
            // simply slow, and is the outcome "there is no timeout" chooses on
            // purpose. A caller who needs to give up races the promise themselves.
            pending.delete(request);
            idle();
            throw error;
        }
        const result = await answer;
        held = graph;
        warm = undefined;
        measured = undefined;
        return result;
    };
    return {
        run(graph) {
            requireLive();
            forget();
            reported = runHere(graph, undefined);
            return reported;
        },
        async runAsync(graph) {
            requireLive();
            forget();
            reported =
                worker === undefined
                    ? runHere(graph, undefined)
                    : await runThere(graph, prepare(graph, config, nodeSize), worker);
            return reported;
        },
        relayout(patch) {
            return relayoutHere(patch);
        },
        async relayoutAsync(patch) {
            if (worker === undefined)
                return relayoutHere(patch);
            // The warm start does not cross, so the run over there is prepared
            // without one, exactly as it was before this method had a region to
            // compute. Both the region and the state it reads are taken before the
            // await, since the pipeline state this engine holds belongs to whichever
            // run settled last and the patch was described against the one it holds
            // now.
            let graph;
            let prepared;
            let region;
            try {
                let previous;
                ({ graph, previous } = forRelayout(patch));
                prepared = prepare(graph, config, nodeSize);
                // Before the post, so an inert patch never leaves this thread. It only
                // reaches here at all when the last run happened here: see `unchanged`.
                const skipped = unchanged(patch, previous, prepared.sizes);
                if (skipped !== undefined)
                    return skipped;
                region = regionFor(graph, patch, previous, prepared.sizes);
            }
            catch (error) {
                forget();
                throw error;
            }
            // A relayout called while this one is in flight would otherwise take the
            // resize path over the graph as it was before this patch.
            forget();
            const next = await runThere(graph, prepared, worker);
            return report(graph, next, region, EVERY_STAGE);
        },
        dispose() {
            if (disposed)
                return;
            disposed = true;
            held = undefined;
            warm = undefined;
            reported = undefined;
            measured = undefined;
            // Rejected before the listener goes, because an answer arriving afterwards
            // reaches nobody and a promise that can never settle is worse than one
            // that settles badly.
            for (const [id, waiting] of [...pending]) {
                pending.delete(id);
                waiting.reject(new EngineStateError('this engine was disposed while a run was in flight'));
            }
            idle();
        },
    };
}
//# sourceMappingURL=engine.js.map