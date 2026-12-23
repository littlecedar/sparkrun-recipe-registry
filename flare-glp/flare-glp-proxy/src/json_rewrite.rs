// SPDX-FileCopyrightText: 2026 Little Cedar Group
//
// SPDX-License-Identifier: AGPL-3.0-or-later

//! Structural top-level JSON scanner and splicer for low-overhead model-alias
//! and Chat `thinking`-alias rewriting.
//!
//! Large request bodies (for example 100K–1M token prompts or strict JSON-schema
//! tool definitions) are scanned linearly at top-level field granularity without
//! deserializing or re-serializing nested arrays/objects. Unsteered requests
//! borrow the input buffer with zero body copy; steered requests splice only the
//! `"model"` and `"core_parameters"` byte spans so exact strict-tool JSON text
//! survives byte-for-byte. Chat Completions requests can also remap legacy
//! `thinking` keys to `enable_thinking`, or remove them when `enable_thinking`
//! is already present, without deserializing the full body.

use std::borrow::Cow;
use std::collections::BTreeMap;

use serde_json::value::RawValue;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ByteSpan {
    pub start: usize,
    pub end: usize,
}

#[derive(Debug, Clone)]
pub struct TopField<'a> {
    pub key: Cow<'a, str>,
    pub key_span: ByteSpan,
    pub value: ByteSpan,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ScanError {
    NotJsonObject,
    Truncated,
    Malformed(&'static str),
}

/// Scans a JSON object's top-level fields without allocating or deserializing
/// nested arrays/objects. Returns fields in wire order and the byte offset of
/// the object's closing `}`.
pub fn scan_top_level_fields(data: &[u8]) -> Result<(Vec<TopField<'_>>, usize), ScanError> {
    let n = data.len();
    let mut i = skip_ws(data, 0);
    if i >= n || data[i] != b'{' {
        return Err(ScanError::NotJsonObject);
    }
    i = skip_ws(data, i + 1);
    if i >= n {
        return Err(ScanError::Truncated);
    }
    if data[i] == b'}' {
        return Ok((Vec::new(), i));
    }

    let mut fields = Vec::with_capacity(8);
    loop {
        if i >= n || data[i] != b'"' {
            return Err(ScanError::Malformed("expected JSON string key"));
        }
        let key_start = i;
        let key_end = skip_json_string(data, i)?;
        let key = decode_json_string(&data[i..key_end])
            .ok_or(ScanError::Malformed("invalid JSON string key"))?;

        i = skip_ws(data, key_end);
        if i >= n || data[i] != b':' {
            return Err(ScanError::Malformed("expected ':' after key"));
        }
        let val_start = skip_ws(data, i + 1);
        let val_end = skip_json_value(data, val_start)?;
        fields.push(TopField {
            key,
            key_span: ByteSpan {
                start: key_start,
                end: key_end,
            },
            value: ByteSpan {
                start: val_start,
                end: val_end,
            },
        });

        i = skip_ws(data, val_end);
        if i >= n {
            return Err(ScanError::Truncated);
        }
        match data[i] {
            b',' => {
                i = skip_ws(data, i + 1);
            }
            b'}' => return Ok((fields, i)),
            _ => return Err(ScanError::Malformed("expected ',' or '}' in JSON object")),
        }
    }
}

#[inline]
fn skip_ws(data: &[u8], mut i: usize) -> usize {
    while i < data.len() {
        match data[i] {
            b' ' | b'\t' | b'\r' | b'\n' => i += 1,
            _ => break,
        }
    }
    i
}

#[inline]
fn skip_json_string(data: &[u8], start: usize) -> Result<usize, ScanError> {
    let n = data.len();
    if start >= n || data[start] != b'"' {
        return Err(ScanError::Malformed("expected '\"'"));
    }
    let mut i = start + 1;
    while i < n {
        let c = data[i];
        if c == b'"' {
            return Ok(i + 1);
        }
        if c == b'\\' {
            if i + 1 >= n {
                return Err(ScanError::Truncated);
            }
            i += 2;
            continue;
        }
        if c < 0x20 {
            return Err(ScanError::Malformed(
                "unescaped control character in JSON string",
            ));
        }
        i += 1;
    }
    Err(ScanError::Truncated)
}

fn skip_json_value(data: &[u8], start: usize) -> Result<usize, ScanError> {
    let n = data.len();
    if start >= n {
        return Err(ScanError::Truncated);
    }
    match data[start] {
        b'"' => skip_json_string(data, start),
        b'{' | b'[' => {
            let mut i = start;
            let mut depth: usize = 0;
            while i < n {
                match data[i] {
                    b'"' => i = skip_json_string(data, i)?,
                    b'{' | b'[' => {
                        depth += 1;
                        i += 1;
                    }
                    b'}' | b']' => {
                        depth -= 1;
                        i += 1;
                        if depth == 0 {
                            return Ok(i);
                        }
                    }
                    _ => i += 1,
                }
            }
            Err(ScanError::Truncated)
        }
        _ => {
            let mut i = start;
            while i < n {
                match data[i] {
                    b' ' | b'\t' | b'\r' | b'\n' | b',' | b'}' | b']' => {
                        if i == start {
                            return Err(ScanError::Malformed("empty JSON primitive"));
                        }
                        return Ok(i);
                    }
                    _ => i += 1,
                }
            }
            if i == start {
                return Err(ScanError::Malformed("empty JSON primitive"));
            }
            Ok(i)
        }
    }
}

pub fn decode_json_string(raw: &[u8]) -> Option<Cow<'_, str>> {
    if raw.len() < 2 || raw[0] != b'"' || raw[raw.len() - 1] != b'"' {
        return None;
    }
    let inner = &raw[1..raw.len() - 1];
    if !inner.contains(&b'\\') {
        return std::str::from_utf8(inner).ok().map(Cow::Borrowed);
    }
    serde_json::from_slice::<String>(raw).ok().map(Cow::Owned)
}

struct ByteReplacement {
    start: usize,
    end: usize,
    body: Vec<u8>,
}

fn apply_replacements(src: &[u8], mut reps: Vec<ByteReplacement>) -> Vec<u8> {
    if reps.is_empty() {
        return src.to_vec();
    }
    reps.sort_by_key(|r| r.start);
    let mut delta: isize = 0;
    for r in &reps {
        delta += r.body.len() as isize - (r.end - r.start) as isize;
    }
    let capacity = (src.len() as isize + delta).max(0) as usize;
    let mut out = Vec::with_capacity(capacity);
    let mut pos = 0;
    for r in reps {
        out.extend_from_slice(&src[pos..r.start]);
        out.extend_from_slice(&r.body);
        pos = r.end;
    }
    out.extend_from_slice(&src[pos..]);
    out
}

/// Returns deletion spans for the selected object members. `removed` must be
/// sorted, unique field indexes relative to `fields`; spans are absolute and
/// non-overlapping. Runs after the first member consume their leading comma;
/// a run starting at the first member consumes the following separator.
fn member_removal_spans(fields: &[TopField<'_>], removed: &[usize]) -> Vec<ByteSpan> {
    let mut spans = Vec::new();
    let mut k = 0;
    while k < removed.len() {
        let first = removed[k];
        let mut last = first;
        while k + 1 < removed.len() && removed[k + 1] == last + 1 {
            k += 1;
            last = removed[k];
        }
        let start = if first == 0 {
            fields[first].key_span.start
        } else {
            fields[first - 1].value.end
        };
        let end = if first == 0 && last + 1 < fields.len() {
            fields[last + 1].key_span.start
        } else {
            fields[last].value.end
        };
        spans.push(ByteSpan { start, end });
        k += 1;
    }
    spans
}

/// How the steering parameter was decided for a rewritten request, mirroring
/// injection semantics without exposing body content.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum SteeringAudit {
    /// Proxy injected the configured alpha (caller omitted the parameter).
    Default(f64),
    /// Caller supplied a numeric value and override was honored.
    Caller(f64),
    /// Caller supplied a non-numeric value and override was honored.
    CallerNonNumeric,
    /// No steering injection (unsteered request, alias-only route, or
    /// non-object core_parameters left for Helios validation).
    None,
    /// Body could not be scanned or parsed for steering metadata.
    Unparsed,
    /// Caller supplied the parameter but override was disabled; proxy injected
    /// the configured alpha.
    OverrideIgnored(f64),
}

impl SteeringAudit {
    /// Effective numeric scale for the log line, or `None` when unknown.
    pub fn scale_string(self) -> Option<String> {
        match self {
            Self::Default(value) | Self::Caller(value) | Self::OverrideIgnored(value)
                if value.is_finite() =>
            {
                serde_json::to_string(&value).ok()
            }
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct RequestMeta {
    pub requested_model: Option<String>,
    pub stream: bool,
    pub steering: SteeringAudit,
}

impl Default for RequestMeta {
    fn default() -> Self {
        Self {
            requested_model: None,
            stream: false,
            steering: SteeringAudit::None,
        }
    }
}

#[derive(Debug, Clone)]
pub struct RewriteResult<'a> {
    pub body: Cow<'a, [u8]>,
    pub steered: bool,
    pub meta: RequestMeta,
}

fn parse_numeric_raw(raw: &RawValue) -> Option<f64> {
    let number: serde_json::Number = serde_json::from_str(raw.get()).ok()?;
    let value = number.as_f64()?;
    value.is_finite().then_some(value)
}

/// Inspects a JSON object request body without re-serializing large nested
/// fields. When top-level `"model"` (using JSON last-key-wins semantics) matches
/// `steered_model`, rewrites every top-level `"model"` to `primary_model` and,
/// when `inject_param` is true, populates `"core_parameters"` with
/// `param_name = alpha` (honoring an explicit caller value when `allow_override`
/// is true). When `normalize_chat_thinking` is true, `thinking` keys at top
/// level and in the effective `chat_template_kwargs` object are remapped to
/// `enable_thinking` (or removed when `enable_thinking` is already present).
/// Returns borrowed input when no edit is required; otherwise returns the
/// rewritten body. The returned `steered` flag is tied strictly to model
/// selection and `meta` carries logging-only request metadata.
#[allow(clippy::too_many_arguments)]
pub fn rewrite_request_body<'a>(
    body: &'a [u8],
    primary_model: &str,
    steered_model: &str,
    param_name: &str,
    alpha: f64,
    inject_param: bool,
    allow_override: bool,
    normalize_chat_thinking: bool,
) -> RewriteResult<'a> {
    let Ok((fields, close_idx)) = scan_top_level_fields(body) else {
        return RewriteResult {
            body: Cow::Borrowed(body),
            steered: false,
            meta: RequestMeta {
                requested_model: None,
                stream: false,
                steering: SteeringAudit::Unparsed,
            },
        };
    };

    let mut model_spans: Vec<ByteSpan> = Vec::new();
    let mut last_model_is_steered = false;
    let mut requested_model: Option<String> = None;
    let mut stream = false;
    let mut core_param_span: Option<ByteSpan> = None;
    let mut last_kwargs_span: Option<ByteSpan> = None;

    for f in &fields {
        match f.key.as_ref() {
            "model" => {
                if let Some(val) = decode_json_string(&body[f.value.start..f.value.end]) {
                    last_model_is_steered = val.as_ref() == steered_model;
                    requested_model = Some(val.into_owned());
                    model_spans.push(f.value);
                } else {
                    last_model_is_steered = false;
                    requested_model = None;
                }
            }
            "stream" => {
                stream = serde_json::from_slice::<bool>(&body[f.value.start..f.value.end])
                    .unwrap_or(false);
            }
            "core_parameters" => {
                core_param_span = Some(f.value);
            }
            "chat_template_kwargs" => {
                last_kwargs_span = Some(f.value);
            }
            _ => {}
        }
    }

    let mut nested_fields: Vec<TopField<'_>> = Vec::new();
    let mut nested_scan_ok = true;
    if normalize_chat_thinking && let Some(span) = last_kwargs_span {
        let raw = &body[span.start..span.end];
        let trimmed = trim_ascii_whitespace(raw);
        if trimmed.first() == Some(&b'{') {
            let offset = span.start + (trimmed.as_ptr() as usize - raw.as_ptr() as usize);
            match scan_top_level_fields(trimmed) {
                Ok((mut sub_fields, _)) => {
                    for field in &mut sub_fields {
                        field.key_span.start += offset;
                        field.key_span.end += offset;
                        field.value.start += offset;
                        field.value.end += offset;
                    }
                    nested_fields = sub_fields;
                }
                Err(_) => nested_scan_ok = false,
            }
        }
    }

    let mut thinking_remaps: Vec<ByteSpan> = Vec::new();
    let mut thinking_removals: Vec<ByteSpan> = Vec::new();
    if normalize_chat_thinking && nested_scan_ok {
        let enable_thinking = fields.iter().any(|f| f.key.as_ref() == "enable_thinking")
            || nested_fields
                .iter()
                .any(|f| f.key.as_ref() == "enable_thinking");
        let top_thinking: Vec<usize> = fields
            .iter()
            .enumerate()
            .filter_map(|(i, f)| (f.key.as_ref() == "thinking").then_some(i))
            .collect();
        let nested_thinking: Vec<usize> = nested_fields
            .iter()
            .enumerate()
            .filter_map(|(i, f)| (f.key.as_ref() == "thinking").then_some(i))
            .collect();
        if !top_thinking.is_empty() || !nested_thinking.is_empty() {
            if enable_thinking {
                thinking_removals.extend(member_removal_spans(&fields, &top_thinking));
                thinking_removals.extend(member_removal_spans(&nested_fields, &nested_thinking));
            } else {
                thinking_remaps.extend(top_thinking.iter().map(|&i| fields[i].key_span));
                thinking_remaps.extend(nested_thinking.iter().map(|&i| nested_fields[i].key_span));
            }
        }
    }

    let steered = last_model_is_steered;
    let mut steering_audit = SteeringAudit::None;
    let mut reps = Vec::new();
    if steered {
        let primary_json =
            serde_json::to_vec(primary_model).expect("string JSON encoding is infallible");
        reps.reserve(model_spans.len() + 1);
        for span in model_spans {
            reps.push(ByteReplacement {
                start: span.start,
                end: span.end,
                body: primary_json.clone(),
            });
        }

        if inject_param {
            let alpha_literal = serde_json::to_string(&alpha).expect("finite f64 encoding");
            let param_key_json =
                serde_json::to_string(param_name).expect("string JSON encoding is infallible");

            match core_param_span {
                None => {
                    steering_audit = SteeringAudit::Default(alpha);
                    let prefix = if fields.is_empty() {
                        r#""core_parameters":{"#
                    } else {
                        r#","core_parameters":{"#
                    };
                    let insert = format!("{prefix}{param_key_json}:{alpha_literal}}}");
                    reps.push(ByteReplacement {
                        start: close_idx,
                        end: close_idx,
                        body: insert.into_bytes(),
                    });
                }
                Some(span) => {
                    let cp_raw = trim_ascii_whitespace(&body[span.start..span.end]);
                    if cp_raw == b"null" {
                        steering_audit = SteeringAudit::Default(alpha);
                        let replacement = format!("{{{param_key_json}:{alpha_literal}}}");
                        reps.push(ByteReplacement {
                            start: span.start,
                            end: span.end,
                            body: replacement.into_bytes(),
                        });
                    } else if cp_raw.first() == Some(&b'{') {
                        match serde_json::from_slice::<BTreeMap<String, Box<RawValue>>>(cp_raw) {
                            Ok(mut cp_map) => {
                                if let Some(caller_raw) = cp_map.get(param_name) {
                                    if allow_override {
                                        steering_audit = match parse_numeric_raw(caller_raw) {
                                            Some(value) => SteeringAudit::Caller(value),
                                            None => SteeringAudit::CallerNonNumeric,
                                        };
                                    } else {
                                        steering_audit = SteeringAudit::OverrideIgnored(alpha);
                                    }
                                } else {
                                    steering_audit = SteeringAudit::Default(alpha);
                                }
                                if (!allow_override || !cp_map.contains_key(param_name))
                                    && let Ok(raw_alpha) = RawValue::from_string(alpha_literal)
                                {
                                    // Parse only the small core_parameters map, preserving exact
                                    // raw JSON literals of sibling keys.
                                    cp_map.insert(param_name.to_owned(), raw_alpha);
                                    if let Ok(encoded) = serde_json::to_vec(&cp_map) {
                                        reps.push(ByteReplacement {
                                            start: span.start,
                                            end: span.end,
                                            body: encoded,
                                        });
                                    }
                                }
                            }
                            Err(_) => {
                                steering_audit = SteeringAudit::Unparsed;
                            }
                        }
                    }
                    // Non-object core_parameters (for example [] or 1) are left
                    // untouched so Helios returns its native validation error.
                }
            }
        }
    }

    for span in thinking_remaps {
        reps.push(ByteReplacement {
            start: span.start,
            end: span.end,
            body: b"\"enable_thinking\"".to_vec(),
        });
    }
    for span in thinking_removals {
        reps.push(ByteReplacement {
            start: span.start,
            end: span.end,
            body: Vec::new(),
        });
    }

    let meta = RequestMeta {
        requested_model,
        stream,
        steering: if steered {
            steering_audit
        } else {
            SteeringAudit::None
        },
    };
    if reps.is_empty() {
        return RewriteResult {
            body: Cow::Borrowed(body),
            steered: false,
            meta,
        };
    }
    RewriteResult {
        body: Cow::Owned(apply_replacements(body, reps)),
        steered,
        meta,
    }
}

/// Rewrites Helios's emitted primary model ID to `steered_model` in top-level
/// `"model"` (Chat, Completions, Messages, Responses) and nested
/// `"message"."model"` (Messages SSE `message_start`) / `"response"."model"`
/// (Responses SSE and WebSocket lifecycle envelopes), leaving generated
/// assistant text untouched.
pub fn rewrite_response_model<'a>(
    payload: &'a [u8],
    primary_model: &str,
    steered_model: &str,
) -> Cow<'a, [u8]> {
    if !contains_subslice(payload, br#""model""#) {
        return Cow::Borrowed(payload);
    }
    let Ok((fields, _)) = scan_top_level_fields(payload) else {
        return Cow::Borrowed(payload);
    };

    let steered_json =
        serde_json::to_vec(steered_model).expect("string JSON encoding is infallible");
    let mut reps: Vec<ByteReplacement> = Vec::new();

    for f in &fields {
        match f.key.as_ref() {
            "model" => {
                if let Some(val) = decode_json_string(&payload[f.value.start..f.value.end])
                    && val.as_ref() == primary_model
                {
                    reps.push(ByteReplacement {
                        start: f.value.start,
                        end: f.value.end,
                        body: steered_json.clone(),
                    });
                }
            }
            "message" | "response" => {
                let sub = &payload[f.value.start..f.value.end];
                if !contains_subslice(sub, br#""model""#) {
                    continue;
                }
                let Ok((sub_fields, _)) = scan_top_level_fields(sub) else {
                    continue;
                };
                for sf in &sub_fields {
                    if sf.key.as_ref() == "model"
                        && let Some(val) = decode_json_string(&sub[sf.value.start..sf.value.end])
                        && val.as_ref() == primary_model
                    {
                        reps.push(ByteReplacement {
                            start: f.value.start + sf.value.start,
                            end: f.value.start + sf.value.end,
                            body: steered_json.clone(),
                        });
                    }
                }
            }
            _ => {}
        }
    }

    if reps.is_empty() {
        Cow::Borrowed(payload)
    } else {
        Cow::Owned(apply_replacements(payload, reps))
    }
}

/// Inspects a client-to-server `/v1/responses` WebSocket text frame. Returns
/// the rewrite result and whether the frame is a `response.create` turn.
pub fn rewrite_ws_client_frame<'a>(
    payload: &'a [u8],
    primary_model: &str,
    steered_model: &str,
    param_name: &str,
    alpha: f64,
    allow_override: bool,
) -> (RewriteResult<'a>, bool) {
    let Ok((fields, _)) = scan_top_level_fields(payload) else {
        return (
            RewriteResult {
                body: Cow::Borrowed(payload),
                steered: false,
                meta: RequestMeta {
                    requested_model: None,
                    stream: false,
                    steering: SteeringAudit::Unparsed,
                },
            },
            false,
        );
    };
    let mut is_create = false;
    for f in &fields {
        if f.key.as_ref() == "type"
            && let Some(val) = decode_json_string(&payload[f.value.start..f.value.end])
        {
            is_create = val.as_ref() == "response.create";
        }
    }
    if !is_create {
        return (
            RewriteResult {
                body: Cow::Borrowed(payload),
                steered: false,
                meta: RequestMeta::default(),
            },
            false,
        );
    }
    let result = rewrite_request_body(
        payload,
        primary_model,
        steered_model,
        param_name,
        alpha,
        true,
        allow_override,
        false,
    );
    (result, true)
}

#[inline]
fn trim_ascii_whitespace(mut bytes: &[u8]) -> &[u8] {
    while let Some((&first, rest)) = bytes.split_first() {
        if first.is_ascii_whitespace() {
            bytes = rest;
        } else {
            break;
        }
    }
    while let Some((&last, rest)) = bytes.split_last() {
        if last.is_ascii_whitespace() {
            bytes = rest;
        } else {
            break;
        }
    }
    bytes
}

#[inline]
fn contains_subslice(haystack: &[u8], needle: &[u8]) -> bool {
    if needle.is_empty() {
        return true;
    }
    haystack.windows(needle.len()).any(|w| w == needle)
}

#[cfg(test)]
mod tests {
    use super::*;

    const PRIMARY: &str = "deepseek-ai/DeepSeek-V4.1-Flash-1214";
    const STEERED: &str = "deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless";

    fn rewrite<'a>(body: &'a str, normalize: bool) -> (Cow<'a, [u8]>, bool) {
        let result = rewrite_request_body(
            body.as_bytes(),
            PRIMARY,
            STEERED,
            "steering_scale",
            1.0,
            true,
            true,
            normalize,
        );
        (result.body, result.steered)
    }

    fn has_key_recursive(value: &serde_json::Value, key: &str) -> bool {
        match value {
            serde_json::Value::Object(map) => {
                map.contains_key(key) || map.values().any(|v| has_key_recursive(v, key))
            }
            serde_json::Value::Array(items) => items.iter().any(|v| has_key_recursive(v, key)),
            _ => false,
        }
    }

    #[test]
    fn zero_copy_unsteered_and_preserves_strict_tool_json() {
        let strict = r#"{"type":"function","function":{"name":"run","strict":true,"parameters":{"type":"object","properties":{"z":{"type":"string"},"a":{"type":"integer"}},"required":["z","a"]}}}"#;

        let unsteered = format!(r#"{{"model":"{PRIMARY}","tools":[{strict}]}}"#);
        let result = rewrite_request_body(
            unsteered.as_bytes(),
            PRIMARY,
            STEERED,
            "steering_scale",
            1.0,
            true,
            true,
            true,
        );
        assert!(!result.steered);
        assert!(matches!(result.body, Cow::Borrowed(_)));
        assert_eq!(result.body.as_ref(), unsteered.as_bytes());

        let steered_req = format!(r#"{{"model":"{STEERED}","tools":[{strict}]}}"#);
        let result = rewrite_request_body(
            steered_req.as_bytes(),
            PRIMARY,
            STEERED,
            "steering_scale",
            1.0,
            true,
            true,
            true,
        );
        assert!(result.steered);
        let out_str = std::str::from_utf8(&result.body).unwrap();
        assert!(out_str.contains(strict));
        let parsed: serde_json::Value = serde_json::from_slice(&result.body).unwrap();
        assert_eq!(parsed["model"], PRIMARY);
        assert_eq!(parsed["core_parameters"]["steering_scale"], 1.0);
    }

    #[test]
    fn thinking_aliases_remap_for_primary_and_steered() {
        let primary = format!(
            r#"{{"model":"{PRIMARY}","thinking":false,"messages":[{{"role":"user","content":"hi"}}]}}"#
        );
        let (out, steered) = rewrite(&primary, true);
        assert!(!steered);
        assert!(matches!(out, Cow::Owned(_)));
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        assert_eq!(parsed["model"], PRIMARY);
        assert_eq!(parsed["enable_thinking"], false);
        assert!(parsed.get("core_parameters").is_none());
        assert!(!has_key_recursive(&parsed, "thinking"));

        let steered_req = format!(
            r#"{{"model":"{STEERED}","chat_template_kwargs":{{"thinking":true,"other":1}},"messages":[]}}"#
        );
        let (out, steered) = rewrite(&steered_req, true);
        assert!(steered);
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        assert_eq!(parsed["model"], PRIMARY);
        assert_eq!(parsed["core_parameters"]["steering_scale"], 1.0);
        assert_eq!(parsed["chat_template_kwargs"]["enable_thinking"], true);
        assert_eq!(parsed["chat_template_kwargs"]["other"], 1);
        assert!(!has_key_recursive(&parsed, "thinking"));
    }

    #[test]
    fn enable_thinking_wins_and_removes_all_thinking_keys() {
        let cases = [
            (
                format!(
                    r#"{{"model":"{PRIMARY}","enable_thinking":true,"thinking":false,"chat_template_kwargs":{{"thinking":true,"enable_thinking":false}}}}"#
                ),
                serde_json::json!(true),
                serde_json::json!({"enable_thinking": false}),
            ),
            (
                format!(
                    r#"{{"model":"{PRIMARY}","thinking":true,"chat_template_kwargs":{{"enable_thinking":false,"other":2}}}}"#
                ),
                serde_json::Value::Null,
                serde_json::json!({"enable_thinking": false, "other": 2}),
            ),
            (
                format!(r#"{{"model":"{PRIMARY}","thinking":"yes","enable_thinking":null}}"#),
                serde_json::Value::Null,
                serde_json::Value::Null,
            ),
            (
                format!(
                    r#"{{"model":"{PRIMARY}","enable_thinking":true,"thinking":"bad","thinking":false}}"#
                ),
                serde_json::json!(true),
                serde_json::Value::Null,
            ),
            (
                format!(
                    r#"{{"model":"{PRIMARY}","enable_thinking":false,"chat_template_kwargs":{{"thinking":true}}}}"#
                ),
                serde_json::json!(false),
                serde_json::json!({}),
            ),
        ];
        for (body, expected_top, expected_nested) in cases {
            let (out, steered) = rewrite(&body, true);
            assert!(!steered);
            let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
            assert_eq!(
                parsed
                    .get("enable_thinking")
                    .cloned()
                    .unwrap_or(serde_json::Value::Null),
                expected_top,
                "body {body}"
            );
            assert!(
                !has_key_recursive(&parsed, "thinking"),
                "thinking remained in {out:?}"
            );
            if !expected_nested.is_null() {
                assert_eq!(
                    parsed["chat_template_kwargs"], expected_nested,
                    "body {body}"
                );
            }
            if body.contains("\"other\":2") {
                assert_eq!(parsed["chat_template_kwargs"]["other"], 2);
            }
        }

        // Middle and first-member removals preserve sibling bytes and validity.
        let body = format!(
            r#"{{"thinking":true,"model":"{PRIMARY}","thinking":"bad","enable_thinking":false,"messages":[]}}"#
        );
        let (out, _) = rewrite(&body, true);
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        assert_eq!(parsed["model"], PRIMARY);
        assert_eq!(parsed["enable_thinking"], false);
        assert_eq!(parsed["messages"], serde_json::json!([]));
        assert!(!has_key_recursive(&parsed, "thinking"));
    }

    #[test]
    fn thinking_without_enable_thinking_remaps_all_values_and_nested_wins() {
        for raw_value in ["true", "false", r#""yes""#, "1", "null"] {
            let body = format!(
                r#"{{"model":"{PRIMARY}","thinking":{raw_value},"chat_template_kwargs":{{"thinking":{raw_value}}}}}"#
            );
            let (out, steered) = rewrite(&body, true);
            assert!(!steered);
            let out_str = std::str::from_utf8(&out).unwrap();
            assert_eq!(
                out_str.matches("\"enable_thinking\"").count(),
                2,
                "expected both keys remapped in {out_str}"
            );
            let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
            let expected: serde_json::Value = serde_json::from_str(raw_value).unwrap();
            assert_eq!(parsed["enable_thinking"], expected);
            assert_eq!(parsed["chat_template_kwargs"]["enable_thinking"], expected);
            assert!(!has_key_recursive(&parsed, "thinking"));
        }

        // Duplicate top-level keys are all remapped and retain last-key-wins.
        let body = format!(r#"{{"model":"{PRIMARY}","thinking":false,"thinking":true}}"#);
        let (out, _) = rewrite(&body, true);
        let out_str = std::str::from_utf8(&out).unwrap();
        assert_eq!(out_str.matches("\"enable_thinking\"").count(), 2);
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        assert_eq!(parsed["enable_thinking"], true);
        assert!(!has_key_recursive(&parsed, "thinking"));
    }

    #[test]
    fn non_object_or_missing_kwargs_only_normalize_top_level() {
        let cases = [
            (None, serde_json::Value::Null),
            (Some(r#"null"#), serde_json::Value::Null),
            (Some(r#"[]"#), serde_json::json!([])),
            (Some(r#""text""#), serde_json::json!("text")),
        ];
        for (raw_kwargs, expected_kwargs) in cases {
            let extra = raw_kwargs
                .map(|raw| format!(r#","chat_template_kwargs":{raw}"#))
                .unwrap_or_default();
            let body = format!(r#"{{"model":"{PRIMARY}","thinking":true{extra}}}"#);
            let (out, steered) = rewrite(&body, true);
            assert!(!steered);
            let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
            assert_eq!(parsed["enable_thinking"], true);
            assert_eq!(
                parsed
                    .get("chat_template_kwargs")
                    .cloned()
                    .unwrap_or(serde_json::Value::Null),
                expected_kwargs
            );
            assert!(!has_key_recursive(&parsed, "thinking"));
        }
    }

    #[test]
    fn malformed_json_and_nested_kwargs_skip_thinking_edits() {
        let bad_top = r#"{"model":"deepseek-ai/DeepSeek-V4.1-Flash-1214","thinking":true"#;
        let (out, steered) = rewrite(bad_top, true);
        assert!(!steered);
        assert!(matches!(out, Cow::Borrowed(_)));
        assert_eq!(out.as_ref(), bad_top.as_bytes());

        let bad_nested = format!(
            r#"{{"model":"{PRIMARY}","thinking":true,"chat_template_kwargs":{{"thinking":false,}}}}"#
        );
        let (out, steered) = rewrite(&bad_nested, true);
        assert!(!steered);
        assert!(matches!(out, Cow::Borrowed(_)));
        assert_eq!(out.as_ref(), bad_nested.as_bytes());

        let bad_nested_steered = format!(
            r#"{{"model":"{STEERED}","thinking":true,"chat_template_kwargs":{{"thinking":false,}}}}"#
        );
        let (out, steered) = rewrite(&bad_nested_steered, true);
        assert!(steered);
        let out_str = std::str::from_utf8(&out).unwrap();
        assert!(out_str.contains(&format!(r#""model":"{PRIMARY}""#)));
        assert!(out_str.contains(r#""core_parameters":{"steering_scale":1.0}"#));
        assert!(out_str.contains(r#""thinking":true"#));
        assert!(out_str.contains(r#""chat_template_kwargs":{"thinking":false,}"#));
        assert!(!out_str.contains("enable_thinking"));
    }

    #[test]
    fn escaped_duplicate_keys_and_duplicate_kwargs_obey_last_key_wins() {
        let escaped = format!(
            r#"{{"model":"{PRIMARY}","think\u0069ng":true,"chat_template_kwargs":{{"think\u0069ng":false}}}}"#
        );
        let (out, _) = rewrite(&escaped, true);
        let out_str = std::str::from_utf8(&out).unwrap();
        assert!(out_str.contains(r#""enable_thinking":true"#));
        assert!(out_str.contains(r#""enable_thinking":false"#));
        assert!(!out_str.contains(r"\u0069"));
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        assert_eq!(parsed["enable_thinking"], true);
        assert_eq!(parsed["chat_template_kwargs"]["enable_thinking"], false);
        assert!(!has_key_recursive(&parsed, "thinking"));

        // Duplicate nested thinking keys both remap and preserve last-key-wins.
        let nested_dups = format!(
            r#"{{"model":"{PRIMARY}","chat_template_kwargs":{{"thinking":false,"thinking":true}}}}"#
        );
        let (out, _) = rewrite(&nested_dups, true);
        let out_str = std::str::from_utf8(&out).unwrap();
        assert_eq!(out_str.matches("\"enable_thinking\"").count(), 2);
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        assert_eq!(parsed["chat_template_kwargs"]["enable_thinking"], true);
        assert!(!has_key_recursive(&parsed, "thinking"));

        // Only the last top-level chat_template_kwargs is effective; the earlier
        // object is left untouched as it is ignored by the engine.
        let duplicate_kwargs = format!(
            r#"{{"model":"{PRIMARY}","thinking":true,"chat_template_kwargs":{{"thinking":false}},"chat_template_kwargs":{{"enable_thinking":true}}}}"#
        );
        let (out, _) = rewrite(&duplicate_kwargs, true);
        let out_str = std::str::from_utf8(&out).unwrap();
        assert!(out_str.contains(r#""chat_template_kwargs":{"thinking":false}"#));
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        assert_eq!(
            parsed["chat_template_kwargs"],
            serde_json::json!({"enable_thinking": true})
        );
        assert!(!parsed.as_object().unwrap().contains_key("thinking"));
    }

    #[test]
    fn flag_false_and_ws_frames_keep_thinking_keys() {
        let body = format!(
            r#"{{"model":"{PRIMARY}","thinking":true,"chat_template_kwargs":{{"thinking":false}}}}"#
        );
        let (out, steered) = rewrite(&body, false);
        assert!(!steered);
        assert!(matches!(out, Cow::Borrowed(_)));
        assert_eq!(out.as_ref(), body.as_bytes());

        let steered_body = format!(
            r#"{{"model":"{STEERED}","thinking":true,"chat_template_kwargs":{{"thinking":false}}}}"#
        );
        let (out, steered) = rewrite(&steered_body, false);
        assert!(steered);
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        assert_eq!(parsed["model"], PRIMARY);
        assert_eq!(parsed["core_parameters"]["steering_scale"], 1.0);
        assert_eq!(parsed["thinking"], true);
        assert_eq!(parsed["chat_template_kwargs"]["thinking"], false);
        assert!(!parsed.as_object().unwrap().contains_key("enable_thinking"));

        let ws = format!(r#"{{"type":"response.create","model":"{STEERED}","thinking":true}}"#);
        let (result, is_create) =
            rewrite_ws_client_frame(ws.as_bytes(), PRIMARY, STEERED, "steering_scale", 1.0, true);
        assert!(is_create);
        assert!(result.steered);
        let parsed: serde_json::Value = serde_json::from_slice(&result.body).unwrap();
        assert_eq!(parsed["model"], PRIMARY);
        assert_eq!(parsed["thinking"], true);
        assert!(!parsed.as_object().unwrap().contains_key("enable_thinking"));
    }

    #[test]
    fn steering_audit_mirrors_injection_semantics() {
        let cases = [
            (
                format!(r#"{{"model":"{STEERED}","messages":[]}}"#),
                true,
                SteeringAudit::Default(1.0),
                "1.0",
            ),
            (
                format!(
                    r#"{{"model":"{STEERED}","core_parameters":{{"steering_scale":2.5,"other":1}}}}"#
                ),
                true,
                SteeringAudit::Caller(2.5),
                "2.5",
            ),
            (
                format!(r#"{{"model":"{STEERED}","core_parameters":{{"steering_scale":"high"}}}}"#),
                true,
                SteeringAudit::CallerNonNumeric,
                "-",
            ),
            (
                format!(r#"{{"model":"{STEERED}","core_parameters":null}}"#),
                true,
                SteeringAudit::Default(1.0),
                "1.0",
            ),
            (
                format!(r#"{{"model":"{STEERED}","core_parameters":[]}}"#),
                true,
                SteeringAudit::None,
                "-",
            ),
            (
                format!(r#"{{"model":"{PRIMARY}","messages":[]}}"#),
                false,
                SteeringAudit::None,
                "-",
            ),
        ];
        for (body, steered, expected, scale) in cases {
            let result = rewrite_request_body(
                body.as_bytes(),
                PRIMARY,
                STEERED,
                "steering_scale",
                1.0,
                true,
                true,
                false,
            );
            assert_eq!(result.steered, steered, "body {body}");
            assert_eq!(result.meta.steering, expected, "body {body}");
            assert_eq!(
                result
                    .meta
                    .steering
                    .scale_string()
                    .as_deref()
                    .unwrap_or("-"),
                scale,
                "body {body}"
            );
        }

        // Override disabled ignores a numeric caller value and injects alpha.
        let body = format!(r#"{{"model":"{STEERED}","core_parameters":{{"steering_scale":2.5}}}}"#);
        let result = rewrite_request_body(
            body.as_bytes(),
            PRIMARY,
            STEERED,
            "steering_scale",
            1.0,
            true,
            false,
            false,
        );
        assert_eq!(result.meta.steering, SteeringAudit::OverrideIgnored(1.0));
        let sent: serde_json::Value = serde_json::from_slice(&result.body).unwrap();
        assert_eq!(sent["core_parameters"]["steering_scale"], 1.0);

        // Alias-only routes (inject_param=false) keep the steered model rewrite
        // and report steering None.
        let body = format!(r#"{{"model":"{STEERED}","prompt":"hi"}}"#);
        let result = rewrite_request_body(
            body.as_bytes(),
            PRIMARY,
            STEERED,
            "steering_scale",
            1.0,
            false,
            true,
            false,
        );
        assert!(result.steered);
        assert_eq!(result.meta.steering, SteeringAudit::None);
        assert_eq!(result.meta.requested_model.as_deref(), Some(STEERED));
    }

    #[test]
    fn request_meta_tracks_requested_model_stream_and_unparsed_bodies() {
        let body = format!(
            r#"{{"model":"{PRIMARY}","stream":true,"model":"{STEERED}","core_parameters":{{"steering_scale":2}}}}"#
        );
        let result = rewrite_request_body(
            body.as_bytes(),
            PRIMARY,
            STEERED,
            "steering_scale",
            1.0,
            true,
            true,
            false,
        );
        assert_eq!(result.meta.requested_model.as_deref(), Some(STEERED));
        assert!(result.meta.stream);
        assert_eq!(result.meta.steering, SteeringAudit::Caller(2.0));

        let non_string_model = format!(r#"{{"model":"{STEERED}","model":123,"stream":"yes"}}"#);
        let result = rewrite_request_body(
            non_string_model.as_bytes(),
            PRIMARY,
            STEERED,
            "steering_scale",
            1.0,
            true,
            true,
            false,
        );
        assert_eq!(result.meta.requested_model, None);
        assert!(!result.meta.stream);
        assert!(!result.steered);

        let malformed = b"{\"model\":";
        let result = rewrite_request_body(
            malformed,
            PRIMARY,
            STEERED,
            "steering_scale",
            1.0,
            true,
            true,
            false,
        );
        assert_eq!(result.meta.steering, SteeringAudit::Unparsed);
        assert_eq!(result.meta.requested_model, None);
        assert!(matches!(result.body, Cow::Borrowed(_)));

        let ws = format!(
            r#"{{"type":"response.create","model":"{STEERED}","stream":true,"core_parameters":{{"steering_scale":1.5}}}}"#
        );
        let (result, is_create) =
            rewrite_ws_client_frame(ws.as_bytes(), PRIMARY, STEERED, "steering_scale", 1.0, true);
        assert!(is_create);
        assert_eq!(result.meta.requested_model.as_deref(), Some(STEERED));
        assert!(result.meta.stream);
        assert_eq!(result.meta.steering, SteeringAudit::Caller(1.5));

        let non_create = format!(r#"{{"type":"response.cancel","model":"{STEERED}"}}"#);
        let (result, is_create) = rewrite_ws_client_frame(
            non_create.as_bytes(),
            PRIMARY,
            STEERED,
            "steering_scale",
            1.0,
            true,
        );
        assert!(!is_create);
        assert!(!result.steered);
        assert!(matches!(result.body, Cow::Borrowed(_)));
    }

    #[test]
    fn response_rewrite_leaves_assistant_text_untouched() {
        let raw = format!(
            r#"{{"id":"chatcmpl-1","model":"{PRIMARY}","choices":[{{"delta":{{"content":"{{\"model\":\"{PRIMARY}\"}}"}}}}]}}"#
        );
        let out = rewrite_response_model(raw.as_bytes(), PRIMARY, STEERED);
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        assert_eq!(parsed["model"], STEERED);
        assert_eq!(
            parsed["choices"][0]["delta"]["content"],
            format!(r#"{{"model":"{PRIMARY}"}}"#)
        );
    }
}
