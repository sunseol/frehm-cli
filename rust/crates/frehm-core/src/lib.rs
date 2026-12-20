//! Frehm standalone Rust video editing engine library.

pub mod agent_api;
pub mod audio;
pub mod cache;
pub mod commands;
pub mod compositor;
pub mod demo;
pub mod engine;
pub mod error;
pub mod json;
#[cfg(frehm_has_libav)]
pub mod libav_io;
pub mod media_io;
pub mod metal;
pub mod mkv_vfr;
pub mod model;
pub mod path_safety;
pub mod png_io;
pub mod preview_player;
pub mod render_ctx;
pub mod sha256;
pub mod spatial;
pub mod text;
pub mod timebase;
pub mod wav_io;

pub const VERSION: &str = env!("CARGO_PKG_VERSION");
