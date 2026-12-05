/** Typed directed graph model: stable node identity, zero dependencies. */
export { Graph } from './graph.js';
// `traversal.ts` is deliberately not exported. Its functions take an
// `AdjacencyView` rather than a `Graph`, which is an internal seam that exists
// so `ancestors` can be `descendants` pointed the other way, and exporting it
// would pin the package to that shape before anything outside has asked for it.
// The traversal surface is the methods on `Graph`. This is the same call M2.2
// made in `@prnt/dagr-layout`, where only `defaultStages` is public.
export { ContainmentCycleError, CycleError, DagrGraphError, DuplicateEdgeError, DuplicateNodeError, DuplicatePortError, EdgeNotFoundError, InvalidGraphJSONError, InvalidIdError, NodeNotFoundError, PortDirectionError, PortInUseError, PortNotFoundError, isDagrGraphError, } from './errors.js';
export { PatchListenerError, apply, invert } from './patch.js';
//# sourceMappingURL=index.js.map