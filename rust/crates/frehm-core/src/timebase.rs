//! Exact rational timebase arithmetic (i128/i128) and CFR/VFR source PTS frame selection.

use std::cmp::Ordering;
use std::ops::{Add, Div, Mul, Neg, Sub};

use crate::error::{FrehmError, FrehmResult};
use crate::json::JsonValue;

#[derive(Debug, Clone, Copy, Eq)]
pub struct Rat {
    pub num: i128,
    pub den: i128, // always > 0
}

fn gcd_u128(mut a: u128, mut b: u128) -> u128 {
    while b != 0 {
        let r = a % b;
        a = b;
        b = r;
    }
    a
}

impl Rat {
    pub fn new(num: i128, den: i128) -> Self {
        assert!(den != 0, "Rat denominator cannot be zero");
        let (n, d) = if den < 0 { (-num, -den) } else { (num, den) };
        if n == 0 {
            return Self { num: 0, den: 1 };
        }
        let g = gcd_u128(n.unsigned_abs(), d.unsigned_abs()) as i128;
        Self {
            num: n / g,
            den: d / g,
        }
    }

    pub fn from_int(n: i128) -> Self {
        Self { num: n, den: 1 }
    }

    pub fn zero() -> Self {
        Self { num: 0, den: 1 }
    }

    pub fn is_zero(self) -> bool {
        self.num == 0
    }

    pub fn to_f64(self) -> f64 {
        (self.num as f64) / (self.den as f64)
    }

    /// Exact floor division matching Python `a // b` (floor toward -infinity).
    pub fn floor_int(self) -> i128 {
        if self.num >= 0 {
            self.num / self.den
        } else {
            -((-self.num + self.den - 1) / self.den)
        }
    }

    /// Approximate float with denominator <= max_den (continued fraction, matching Python Fraction.limit_denominator).
    pub fn from_f64_limit(x: f64, max_den: i128) -> FrehmResult<Self> {
        if !x.is_finite() {
            return Err(FrehmError::new(
                "FREHM_E_SCHEMA_INVALID",
                "Non-finite float rational",
            ));
        }
        if x == 0.0 {
            return Ok(Self::zero());
        }
        let sign = if x < 0.0 { -1 } else { 1 };
        let ax = x.abs();
        let mut p0: i128 = 0;
        let mut q0: i128 = 1;
        let mut p1: i128 = 1;
        let mut q1: i128 = 0;
        let mut rem = ax;
        for _ in 0..64 {
            let a = rem.floor() as i128;
            let q2 = q0 + a * q1;
            if q2 > max_den {
                let k = (max_den - q0) / q1;
                let cand_p = p0 + k * p1;
                let cand_q = q0 + k * q1;
                let err1 = (ax - (p1 as f64) / (q1 as f64)).abs();
                let err2 = (ax - (cand_p as f64) / (cand_q as f64)).abs();
                return Ok(if err2 < err1 {
                    Self::new(sign * cand_p, cand_q)
                } else {
                    Self::new(sign * p1, q1)
                });
            }
            let p2 = p0 + a * p1;
            p0 = p1;
            q0 = q1;
            p1 = p2;
            q1 = q2;
            let frac = rem - (a as f64);
            if frac < 1e-12 {
                break;
            }
            rem = 1.0 / frac;
        }
        Ok(Self::new(sign * p1, q1))
    }
}

impl PartialEq for Rat {
    fn eq(&self, other: &Self) -> bool {
        self.num == other.num && self.den == other.den
    }
}

impl Ord for Rat {
    fn cmp(&self, other: &Self) -> Ordering {
        (self.num * other.den).cmp(&(other.num * self.den))
    }
}

impl PartialOrd for Rat {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Add for Rat {
    type Output = Self;
    fn add(self, rhs: Self) -> Self {
        let g = gcd_u128(self.den.unsigned_abs(), rhs.den.unsigned_abs()) as i128;
        let a = self.num * (rhs.den / g);
        let b = rhs.num * (self.den / g);
        Self::new(a + b, (self.den / g) * rhs.den)
    }
}

impl Sub for Rat {
    type Output = Self;
    fn sub(self, rhs: Self) -> Self {
        let g = gcd_u128(self.den.unsigned_abs(), rhs.den.unsigned_abs()) as i128;
        let a = self.num * (rhs.den / g);
        let b = rhs.num * (self.den / g);
        Self::new(a - b, (self.den / g) * rhs.den)
    }
}

impl Mul for Rat {
    type Output = Self;
    fn mul(self, rhs: Self) -> Self {
        let g1 = gcd_u128(self.num.unsigned_abs(), rhs.den.unsigned_abs()) as i128;
        let g2 = gcd_u128(rhs.num.unsigned_abs(), self.den.unsigned_abs()) as i128;
        Self::new(
            (self.num / g1) * (rhs.num / g2),
            (self.den / g2) * (rhs.den / g1),
        )
    }
}

impl Div for Rat {
    type Output = Self;
    fn div(self, rhs: Self) -> Self {
        assert!(rhs.num != 0, "Division by zero Rat");
        self * Rat::new(rhs.den, rhs.num)
    }
}

impl Neg for Rat {
    type Output = Self;
    fn neg(self) -> Self {
        Self {
            num: -self.num,
            den: self.den,
        }
    }
}

pub fn round_half_away_from_zero(val: Rat) -> i64 {
    if val.num >= 0 {
        ((val.num * 2 + val.den) / (val.den * 2)) as i64
    } else {
        -(((-val.num) * 2 + val.den) / (val.den * 2)) as i64
    }
}

pub fn parse_rational_str(s: &str, field_name: &str) -> FrehmResult<Rat> {
    let trimmed = s.trim();
    if let Some((a, b)) = trimmed.split_once('/') {
        let num: i128 = a.trim().parse().map_err(|_| {
            FrehmError::new(
                "FREHM_E_SCHEMA_INVALID",
                format!("Invalid rational string for {}: {:?}", field_name, s),
            )
        })?;
        let den: i128 = b.trim().parse().map_err(|_| {
            FrehmError::new(
                "FREHM_E_SCHEMA_INVALID",
                format!("Invalid rational string for {}: {:?}", field_name, s),
            )
        })?;
        if den <= 0 {
            return Err(FrehmError::new(
                "FREHM_E_SCHEMA_INVALID",
                format!("{} denominator must be > 0", field_name),
            ));
        }
        return Ok(Rat::new(num, den));
    }
    if let Ok(iv) = trimmed.parse::<i128>() {
        return Ok(Rat::from_int(iv));
    }
    if let Ok(fv) = trimmed.parse::<f64>() {
        return Rat::from_f64_limit(fv, 1_000_000);
    }
    Err(FrehmError::new(
        "FREHM_E_SCHEMA_INVALID",
        format!("Unsupported rational string for {}: {:?}", field_name, s),
    ))
}

pub fn parse_rational_json(val: &JsonValue, field_name: &str) -> FrehmResult<Rat> {
    match val {
        JsonValue::Bool(_) => Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("{} cannot be boolean", field_name),
        )),
        JsonValue::Int(i) => Ok(Rat::from_int(*i as i128)),
        JsonValue::Float(f) => Rat::from_f64_limit(*f, 1_000_000),
        JsonValue::Str(s) => {
            if !s.contains('/') {
                return Err(FrehmError::new(
                    "FREHM_E_SCHEMA_INVALID",
                    format!("Unsupported rational value for {}: {:?}", field_name, s),
                ));
            }
            parse_rational_str(s, field_name)
        }
        JsonValue::Array(items) if items.len() == 2 => {
            let num = items[0].as_i64().ok_or_else(|| {
                FrehmError::new(
                    "FREHM_E_SCHEMA_INVALID",
                    format!("{} rational pair must contain integers", field_name),
                )
            })?;
            let den = items[1].as_i64().ok_or_else(|| {
                FrehmError::new(
                    "FREHM_E_SCHEMA_INVALID",
                    format!("{} rational pair must contain integers", field_name),
                )
            })?;
            if den <= 0 {
                return Err(FrehmError::new(
                    "FREHM_E_SCHEMA_INVALID",
                    format!("{} denominator must be > 0", field_name),
                ));
            }
            Ok(Rat::new(num as i128, den as i128))
        }
        _ => Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Unsupported rational value for {}", field_name),
        )),
    }
}

#[derive(Debug, Clone, Copy)]
pub struct RationalTime {
    pub fps: Rat,
}

impl RationalTime {
    pub fn new(fps: Rat) -> FrehmResult<Self> {
        if fps.num <= 0 {
            return Err(FrehmError::new("FREHM_E_SCHEMA_INVALID", "FPS must be > 0"));
        }
        Ok(Self { fps })
    }

    pub fn frame_to_seconds(&self, frame_index: i64) -> Rat {
        Rat::from_int(frame_index as i128) / self.fps
    }

    pub fn seconds_to_frame(&self, seconds: Rat) -> i64 {
        round_half_away_from_zero(seconds * self.fps)
    }

    pub fn frame_to_audio_sample(&self, frame_index: i64, sample_rate: i64) -> i64 {
        round_half_away_from_zero(
            self.frame_to_seconds(frame_index) * Rat::from_int(sample_rate as i128),
        )
    }

    pub fn frame_to_pts_ticks(&self, frame_index: i64, time_base: Rat, origin: i64) -> i64 {
        origin + round_half_away_from_zero(self.frame_to_seconds(frame_index) / time_base)
    }
}

pub fn select_vfr_source_frame(
    pts_ticks: &[i64],
    time_base: Rat,
    target_seconds: Rat,
) -> FrehmResult<usize> {
    if pts_ticks.is_empty() {
        return Err(FrehmError::new(
            "FREHM_E_INVALID_RANGE",
            "VFR PTS table is empty",
        ));
    }
    if target_seconds <= Rat::from_int(pts_ticks[0] as i128) * time_base {
        return Ok(0);
    }
    let target_ticks_exact = target_seconds / time_base;
    let target_floor = target_ticks_exact.floor_int() as i64;
    // upper_bound (bisect_right) - 1
    let mut lo = 0usize;
    let mut hi = pts_ticks.len();
    while lo < hi {
        let mid = lo + (hi - lo) / 2;
        if pts_ticks[mid] <= target_floor {
            lo = mid + 1;
        } else {
            hi = mid;
        }
    }
    let idx = lo.saturating_sub(1).min(pts_ticks.len() - 1);
    Ok(idx)
}

#[allow(clippy::too_many_arguments)]
pub fn select_source_frame_index(
    local_timeline_frame: i64,
    timeline_fps: Rat,
    source_in_frame: i64,
    source_out_frame: Option<i64>,
    source_in_phase_frames: Rat,
    source_in_sec: Option<Rat>,
    source_out_sec: Option<Rat>,
    speed: Rat,
    source_fps: Rat,
    source_frame_count: i64,
    source_vfr_pts: Option<&[i64]>,
    source_time_base: Option<Rat>,
) -> FrehmResult<usize> {
    if speed.num <= 0 {
        return Err(FrehmError::new(
            "FREHM_E_INVALID_RANGE",
            "Clip speed must be > 0",
        ));
    }
    let local_sec = (Rat::from_int(local_timeline_frame as i128) / timeline_fps) * speed;

    let idx: i64 = if let (Some(pts), Some(tb)) = (source_vfr_pts, source_time_base) {
        if !pts.is_empty() {
            let base_sec = if let Some(s) = source_in_sec {
                s
            } else {
                let bi = source_in_frame.clamp(0, (pts.len() - 1) as i64) as usize;
                let mut b = Rat::from_int(pts[bi] as i128) * tb;
                if !source_in_phase_frames.is_zero() {
                    b = b + (source_in_phase_frames / source_fps);
                }
                b
            };
            let mut target_sec = base_sec + local_sec;
            if let Some(so_s) = source_out_sec {
                if target_sec >= so_s {
                    let eps = Rat::new(1, 1_000_000);
                    let clamped = so_s - eps;
                    target_sec = if clamped > base_sec {
                        clamped
                    } else {
                        base_sec
                    };
                }
            }
            select_vfr_source_frame(pts, tb, target_sec)? as i64
        } else {
            let exact = if let Some(s) = source_in_sec {
                (s + local_sec) * source_fps
            } else {
                Rat::from_int(source_in_frame as i128)
                    + source_in_phase_frames
                    + local_sec * source_fps
            };
            exact.floor_int() as i64
        }
    } else {
        let exact = if let Some(s) = source_in_sec {
            (s + local_sec) * source_fps
        } else {
            Rat::from_int(source_in_frame as i128) + source_in_phase_frames + local_sec * source_fps
        };
        exact.floor_int() as i64
    };

    let max_idx = (source_frame_count - 1).max(0);
    let hi = if let Some(so_f) = source_out_frame {
        (so_f - 1).min(max_idx)
    } else if let Some(so_s) = source_out_sec {
        if source_vfr_pts.map(|p| !p.is_empty()).unwrap_or(false) && source_time_base.is_some() {
            max_idx
        } else {
            let hi_exact = so_s * source_fps;
            let mut hi_f = hi_exact.floor_int() as i64;
            if hi_exact.num % hi_exact.den == 0 {
                hi_f -= 1;
            }
            hi_f.min(max_idx)
        }
    } else {
        max_idx
    };
    let hi = hi.max(0);
    let lo = if source_in_sec.is_none() {
        source_in_frame.min(hi).max(0)
    } else {
        0
    };
    Ok(idx.clamp(lo, hi) as usize)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_ntsc_and_vfr_selection() {
        let rt = RationalTime::new(Rat::new(30000, 1001)).unwrap();
        assert_eq!(rt.frame_to_audio_sample(30, 48000), 48048);
        assert_eq!(round_half_away_from_zero(Rat::new(1, 2)), 1);
        assert_eq!(round_half_away_from_zero(Rat::new(-1, 2)), -1);
        let pts = [0i64, 50, 70, 120];
        assert_eq!(
            select_vfr_source_frame(&pts, Rat::new(1, 1000), Rat::new(69, 1000)).unwrap(),
            1
        );
        assert_eq!(
            select_vfr_source_frame(&pts, Rat::new(1, 1000), Rat::new(70, 1000)).unwrap(),
            2
        );
    }
}
