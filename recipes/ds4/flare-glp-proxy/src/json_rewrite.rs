// SPDX-FileCopyrightText: 2026 Little Cedar Group
//
// SPDX-License-Identifier: AGPL-3.0-or-later

//! Structural top-level JSON scanner and splicer for low-overhead model-alias
//! rewriting.
//!
//! Large request bodies (for example 100K–1M token prompts or strict JSON-schema
//! tool definitions) are scanned linearly at top-level field granularity without
//! deserializing or re-serializing nested arrays/objects. Unsteered requests
//! borrow the input buffer with zero body copy; steered requests splice only the
//! `"model"` and `"core_parameters"` byte spans so exact strict-tool JSON text
//! survives byte-for-byte.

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

/// Inspects a JSON object request body without re-serializing large nested
/// fields. When top-level `"model"` (using JSON last-key-wins semantics) matches
/// `steered_model`, returns `(Cow::Owned(rewritten), true)` with `"model"`
/// replaced by `primary_model` and, when `inject_param` is true,
/// `"core_parameters"` populated with `param_name = alpha` (honoring an explicit
/// caller value when `allow_override` is true). Otherwise returns
/// `(Cow::Borrowed(body), false)` without allocating a body copy.
pub fn rewrite_request_body<'a>(
    body: &'a [u8],
    primary_model: &str,
    steered_model: &str,
    param_name: &str,
    alpha: f64,
    inject_param: bool,
    allow_override: bool,
) -> (Cow<'a, [u8]>, bool) {
    let Ok((fields, close_idx)) = scan_top_level_fields(body) else {
        return (Cow::Borrowed(body), false);
    };

    let mut model_spans: Vec<ByteSpan> = Vec::new();
    let mut last_model_is_steered = false;
    let mut core_param_span: Option<ByteSpan> = None;

    for f in &fields {
        match f.key.as_ref() {
            "model" => {
                if let Some(val) = decode_json_string(&body[f.value.start..f.value.end]) {
                    last_model_is_steered = val.as_ref() == steered_model;
                    model_spans.push(f.value);
                } else {
                    last_model_is_steered = false;
                }
            }
            "core_parameters" => {
                core_param_span = Some(f.value);
            }
            _ => {}
        }
    }

    if !last_model_is_steered {
        return (Cow::Borrowed(body), false);
    }

    let primary_json = serde_json::to_vec(primary_model).expect("string JSON encoding is infallible");
    let mut reps = Vec::with_capacity(model_spans.len() + 1);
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
                    let replacement = format!("{{{param_key_json}:{alpha_literal}}}");
                    reps.push(ByteReplacement {
                        start: span.start,
                        end: span.end,
                        body: replacement.into_bytes(),
                    });
                } else if cp_raw.first() == Some(&b'{')
                    && let Ok(mut cp_map) =
                        serde_json::from_slice::<BTreeMap<String, Box<RawValue>>>(cp_raw)
                    && (!allow_override || !cp_map.contains_key(param_name))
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
                // Non-object core_parameters (for example [] or 1) are left
                // untouched so Helios returns its native validation error.
            }
        }
    }

    (Cow::Owned(apply_replacements(body, reps)), true)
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

    let steered_json = serde_json::to_vec(steered_model).expect("string JSON encoding is infallible");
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
/// `(payload, is_response_create, is_steered)`.
pub fn rewrite_ws_client_frame<'a>(
    payload: &'a [u8],
    primary_model: &str,
    steered_model: &str,
    param_name: &str,
    alpha: f64,
    allow_override: bool,
) -> (Cow<'a, [u8]>, bool, bool) {
    let Ok((fields, _)) = scan_top_level_fields(payload) else {
        return (Cow::Borrowed(payload), false, false);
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
        return (Cow::Borrowed(payload), false, false);
    }
    let (rewritten, steered) = rewrite_request_body(
        payload,
        primary_model,
        steered_model,
        param_name,
        alpha,
        true,
        allow_override,
    );
    (rewritten, true, steered)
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

    #[test]
    fn zero_copy_unsteered_and_preserves_strict_tool_json() {
        let primary = "deepseek-ai/DeepSeek-V4.1-Flash-1214";
        let steered = "deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless";
        let strict = r#"{"type":"function","function":{"name":"run","strict":true,"parameters":{"type":"object","properties":{"z":{"type":"string"},"a":{"type":"integer"}},"required":["z","a"]}}}"#;

        let unsteered = format!(r#"{{"model":"{primary}","tools":[{strict}]}}"#);
        let (out, flag) = rewrite_request_body(
            unsteered.as_bytes(),
            primary,
            steered,
            "steering_scale",
            1.0,
            true,
            true,
        );
        assert!(!flag);
        assert!(matches!(out, Cow::Borrowed(_)));

        let steered_req = format!(r#"{{"model":"{steered}","tools":[{strict}]}}"#);
        let (out, flag) = rewrite_request_body(
            steered_req.as_bytes(),
            primary,
            steered,
            "steering_scale",
            1.0,
            true,
            true,
        );
        assert!(flag);
        let out_str = std::str::from_utf8(&out).unwrap();
        assert!(out_str.contains(strict));
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        assert_eq!(parsed["model"], primary);
        assert_eq!(parsed["core_parameters"]["steering_scale"], 1.0);
    }

    #[test]
    fn response_rewrite_leaves_assistant_text_untouched() {
        let primary = "deepseek-ai/DeepSeek-V4.1-Flash-1214";
        let steered = "deepseek-ai/DeepSeek-V4.1-Flash-1214-Weightless";
        let raw = format!(
            r#"{{"id":"chatcmpl-1","model":"{primary}","choices":[{{"delta":{{"content":"{{\"model\":\"{primary}\"}}"}}}}]}}"#
        );
        let out = rewrite_response_model(raw.as_bytes(), primary, steered);
        let parsed: serde_json::Value = serde_json::from_slice(&out).unwrap();
        assert_eq!(parsed["model"], steered);
        assert_eq!(
            parsed["choices"][0]["delta"]["content"],
            format!(r#"{{"model":"{primary}"}}"#)
        );
    }
}
