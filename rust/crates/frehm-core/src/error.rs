//! Structured engine errors and CLI exit-code mapping matching Frehm JSON contract.

use std::fmt;

use crate::json::JsonValue;

pub const EXIT_OK: i32 = 0;
pub const EXIT_VALIDATION: i32 = 1;
pub const EXIT_INPUT: i32 = 2;
pub const EXIT_RUNTIME: i32 = 3;

#[derive(Debug, Clone)]
pub struct FrehmError {
    pub code: String,
    pub message: String,
    pub path: Option<String>,
    pub details: Option<JsonValue>,
}

impl FrehmError {
    pub fn new(code: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            code: code.into(),
            message: message.into(),
            path: None,
            details: None,
        }
    }

    pub fn with_path(mut self, path: impl Into<String>) -> Self {
        self.path = Some(path.into());
        self
    }

    pub fn with_details(mut self, details: JsonValue) -> Self {
        self.details = Some(details);
        self
    }

    pub fn exit_code(&self) -> i32 {
        match self.code.as_str() {
            "FREHM_E_SCHEMA_INVALID"
            | "FREHM_E_RESOURCE_LIMIT"
            | "FREHM_E_REVISION_CONFLICT"
            | "FREHM_E_BATCH_ROLLED_BACK"
            | "FREHM_E_DUPLICATE_ID"
            | "FREHM_E_INVALID_RANGE"
            | "FREHM_E_NOT_FOUND"
            | "FREHM_E_HISTORY_EMPTY" => EXIT_VALIDATION,
            "FREHM_E_MEDIA_MISSING"
            | "FREHM_E_OVERWRITE_PROTECTED"
            | "FREHM_E_CACHE_UNSAFE_DIR" => EXIT_INPUT,
            _ => EXIT_RUNTIME,
        }
    }

    pub fn to_json(&self) -> JsonValue {
        let mut pairs = vec![
            ("code".to_string(), JsonValue::Str(self.code.clone())),
            ("message".to_string(), JsonValue::Str(self.message.clone())),
        ];
        if let Some(ref p) = self.path {
            pairs.push(("path".to_string(), JsonValue::Str(p.clone())));
        }
        if let Some(ref d) = self.details {
            let non_empty = match d {
                JsonValue::Object(v) => !v.is_empty(),
                _ => true,
            };
            if non_empty {
                pairs.push(("details".to_string(), d.clone()));
            }
        }
        JsonValue::Object(pairs)
    }
}

impl fmt::Display for FrehmError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "[{}] {}", self.code, self.message)
    }
}

impl std::error::Error for FrehmError {}

pub type FrehmResult<T> = Result<T, FrehmError>;
