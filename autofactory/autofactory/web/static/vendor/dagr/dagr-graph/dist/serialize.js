/**
 * The JSON form of a graph: what a document looks like, and the validator that
 * decides whether an untrusted value is one.
 *
 * Construction is deliberately not here. `Graph.toJSON` projects a graph into
 * these types and `Graph.fromJSON` replays a validated document through the
 * public constructors, both in `graph.ts`, which lets this module be what
 * `traversal.ts` is: a leaf `Graph` imports and that imports no `Graph` back.
 * The seam buys more than the absent cycle. Validation is a pure function from
 * `unknown` to a document, which is the half worth reading and testing on its
 * own, and keeping it away from a `Graph` under construction is what makes
 * "every shape error is found before anything is built" a fact about where the
 * code sits rather than a discipline someone has to keep.
 *
 * A document is a plain JavaScript value, not a string. `JSON.stringify` and
 * `JSON.parse` stay the caller's to call, which is what lets a document be
 * embedded in a larger file, structurally cloned, or diffed without being
 * serialised twice.
 */
import { InvalidGraphJSONError } from './errors.js';
/**
 * The only version this package writes or reads. A document tagged anything
 * else is refused at the door: a reader that guessed would corrupt a graph
 * quietly, and there is nothing yet to be backwards compatible with.
 */
const VERSION = 1;
/**
 * Every member of {@link PortDirection}, keyed so the compiler keeps the list
 * complete. The same trick `KNOWN_CODES` uses in `errors.ts`: widening the
 * union without widening this is a type error, so the runtime check cannot fall
 * behind the type it enforces.
 */
const PORT_DIRECTIONS = {
    in: true,
    out: true,
    inout: true,
};
/** The same three directions as a set, for the membership test below. */
const PORT_DIRECTION_SET = new Set(Object.keys(PORT_DIRECTIONS));
/** The path of the document itself, so a root failure still names a field. */
const ROOT = '(root)';
/**
 * A record, meaning an object that is neither `null` nor an array.
 *
 * Arrays are excluded explicitly. `typeof [] === 'object'` and an array is
 * missing every key a record needs, so without this one test an array would
 * reach the field checks and fail somewhere less honest than here.
 */
function requireRecord(value, path) {
    if (typeof value !== 'object' || value === null || Array.isArray(value)) {
        throw new InvalidGraphJSONError(path, 'an object');
    }
    return value;
}
/** An array, which is the one shape a listing may take. */
function requireArray(value, path) {
    if (!Array.isArray(value))
        throw new InvalidGraphJSONError(path, 'an array');
    return value;
}
/**
 * A non-empty string, which is what every string field in the format is.
 *
 * Emptiness is checked here rather than left to `InvalidIdError` because it is
 * decidable from the format alone: `''` is refusable looking at one field, with
 * no knowledge of the rest of the document, which is the line this module draws
 * between shape and content. Leaving it to the graph made it the one content
 * failure with nothing to search a large file for, since `InvalidIdError`
 * carries a kind and an id that is the empty string and so names no position.
 *
 * This does not take the rule away from `InvalidIdError`, which still owns it
 * for `addNode`, `addEdge`, and `addPort`. Those see a call, not a document,
 * and have no path to offer.
 */
function requireString(value, path) {
    if (typeof value !== 'string')
        throw new InvalidGraphJSONError(path, 'a string');
    // Said separately from the type check, so the message names which of the two
    // went wrong rather than making a reader guess from a value they cannot see.
    if (value === '')
        throw new InvalidGraphJSONError(path, 'a non-empty string');
    return value;
}
/** An optional string, an absent key and an `undefined` reading the same way. */
function optionalString(value, path) {
    if (value === undefined)
        return undefined;
    return requireString(value, path);
}
/**
 * An attribute bag, checked for being a bag and not for what is in it.
 *
 * The graph never reads an attribute, so serialization has no business
 * validating, repairing, or cloning one: values pass through by reference and
 * are the caller's problem exactly as they are on `addNode({ attrs })`. The bag
 * itself is still checked, because a `nodes[0].attrs` of `7` is a document that
 * means nothing rather than a value the graph would have taken.
 */
function optionalAttrs(value, path) {
    if (value === undefined)
        return undefined;
    return requireRecord(value, path);
}
/** One port declaration. */
function parsePort(value, path) {
    const port = requireRecord(value, path);
    const direction = port['direction'];
    if (typeof direction !== 'string' || !PORT_DIRECTION_SET.has(direction)) {
        throw new InvalidGraphJSONError(`${path}.direction`, '"in", "out", or "inout"');
    }
    return {
        id: requireString(port['id'], `${path}.id`),
        // The membership test above is what makes this assertion true. It is the
        // one place the module crosses from an untrusted string to the union, and
        // `PORT_DIRECTIONS` is what stops the two drifting apart.
        direction: direction,
    };
}
/** One node declaration, with its ports when it has any. */
function parseNode(value, path) {
    const node = requireRecord(value, path);
    const id = requireString(node['id'], `${path}.id`);
    const attrs = optionalAttrs(node['attrs'], `${path}.attrs`);
    const parent = optionalString(node['parent'], `${path}.parent`);
    const rawPorts = node['ports'];
    const ports = rawPorts === undefined
        ? undefined
        : requireArray(rawPorts, `${path}.ports`).map((port, index) => parsePort(port, `${path}.ports[${String(index)}]`));
    // Spread rather than assigned, because `exactOptionalPropertyTypes` draws the
    // distinction between absent and present-and-undefined, and the format says
    // absent.
    return {
        id,
        ...(attrs === undefined ? {} : { attrs }),
        ...(ports === undefined ? {} : { ports }),
        ...(parent === undefined ? {} : { parent }),
    };
}
/** One edge declaration. */
function parseEdge(value, path) {
    const edge = requireRecord(value, path);
    const attrs = optionalAttrs(edge['attrs'], `${path}.attrs`);
    const sourcePort = optionalString(edge['sourcePort'], `${path}.sourcePort`);
    const targetPort = optionalString(edge['targetPort'], `${path}.targetPort`);
    return {
        id: requireString(edge['id'], `${path}.id`),
        source: requireString(edge['source'], `${path}.source`),
        target: requireString(edge['target'], `${path}.target`),
        ...(attrs === undefined ? {} : { attrs }),
        ...(sourcePort === undefined ? {} : { sourcePort }),
        ...(targetPort === undefined ? {} : { targetPort }),
    };
}
/**
 * Reads an untrusted value as a document, or refuses it.
 *
 * Pure: nothing is constructed, nothing is mutated, and the attribute bags come
 * back by reference. Every shape failure throws {@link InvalidGraphJSONError}
 * carrying the path of the offending field, and the whole document is checked
 * before `Graph.fromJSON` builds any of it, so a shape error can never leave a
 * half-built graph behind.
 *
 * Keys the format does not name are ignored rather than refused. `version` is
 * how a document says it means something new, so refusing unknown keys would
 * buy a typo check at the price of making every additive change a breaking one,
 * and a document annotated by some other tool stays readable here.
 *
 * @throws {InvalidGraphJSONError} when the value is not a version 1 document.
 */
export function parseGraphJSON(value) {
    const document = requireRecord(value, ROOT);
    if (document['version'] !== VERSION) {
        throw new InvalidGraphJSONError('version', String(VERSION));
    }
    const attrs = optionalAttrs(document['attrs'], 'attrs');
    const nodes = requireArray(document['nodes'], 'nodes').map((node, index) => parseNode(node, `nodes[${String(index)}]`));
    const edges = requireArray(document['edges'], 'edges').map((edge, index) => parseEdge(edge, `edges[${String(index)}]`));
    return { version: VERSION, ...(attrs === undefined ? {} : { attrs }), nodes, edges };
}
//# sourceMappingURL=serialize.js.map