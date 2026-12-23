//! Numbers and scalars of the observation language: exact, never binary floating point.
use std::borrow::Cow;
use std::cmp::Ordering;

use crate::py_text::PyInt;
use crate::trace_json::{int_str, PyVal};

/// Why an expression has no value for one snapshot.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Fault {
    /// A JSON path that does not exist.
    Undefined(String),
    Type(String),
    /// The projection is not defined for this value: a failed observation, not an error of the tool.
    NotTotal(String),
    /// A resource limit: no verdict.
    Limit(String),
}
pub type Ev<T> = Result<T, Fault>;

/// `coefficient * 10^exponent`; `dec` tells a decimal from an integer.
#[derive(Debug, Clone, Copy)]
pub struct Num {
    pub dec: bool,
    m: i128,
    e: i32,
}

pub fn too_large() -> Fault {
    Fault::Limit("a number needs more than 38 significant digits (no verdict)".into())
}

impl Num {
    /// The same number, as an integer literal gives it.
    pub fn integer(self) -> Num {
        Num { dec: false, ..self }
    }
    pub fn int(v: i128) -> Self {
        Num { dec: false, m: v, e: 0 }
    }
    fn py_int(v: &PyInt) -> Ev<Self> {
        int_str(v).parse().map(Num::int).map_err(|_| too_large())
    }
    /// `[-]digits[.digits][e[+-]digits]`, as a JSON or projection number is written.
    pub fn decimal(text: &str) -> Ev<Self> {
        let (body, exp) = match text.find(['e', 'E']) {
            Some(i) => (&text[..i], text[i + 1..].parse::<i32>().map_err(|_| too_large())?),
            None => (text, 0),
        };
        let (whole, frac) = body.split_once('.').unwrap_or((body, ""));
        let m = format!("{whole}{frac}").parse().map_err(|_| too_large())?;
        let e = exp.checked_sub(frac.len() as i32).ok_or_else(too_large)?;
        Ok(Num { dec: true, m, e })
    }
    /// The coefficient at the smaller exponent `e`.
    fn at(self, e: i32) -> Option<i128> {
        if self.m == 0 {
            return Some(0);
        }
        10i128.checked_pow(u32::try_from(self.e.checked_sub(e)?).ok()?)?.checked_mul(self.m)
    }
    pub fn compare(self, other: Num) -> Ordering {
        let e = self.e.min(other.e);
        if let (Some(a), Some(b)) = (self.at(e), other.at(e)) {
            return a.cmp(&b);
        }
        // No common scale: the sign, then the position of the first digit, then the digits from there on.
        let key = |n: Num| {
            let digits = n.m.unsigned_abs().to_string();
            (i64::from(n.e) + digits.len() as i64, digits.trim_end_matches('0').to_owned())
        };
        let sign = self.m.signum().cmp(&other.m.signum());
        sign.then_with(|| if self.m < 0 { key(other).cmp(&key(self)) } else { key(self).cmp(&key(other)) })
    }
    pub fn arith(op: char, a: Num, b: Num) -> Ev<Num> {
        let dec = a.dec || b.dec;
        if op == '*' {
            let m = a.m.checked_mul(b.m).ok_or_else(too_large)?;
            return Ok(Num { dec, m, e: a.e.checked_add(b.e).ok_or_else(too_large)? });
        }
        let e = a.e.min(b.e);
        let (x, y) = (a.at(e).ok_or_else(too_large)?, b.at(e).ok_or_else(too_large)?);
        let m = if op == '+' { x.checked_add(y) } else { x.checked_sub(y) };
        Ok(Num { dec, m: m.ok_or_else(too_large)?, e })
    }
    pub fn negate(self) -> Ev<Num> {
        Ok(Num { m: self.m.checked_neg().ok_or_else(too_large)?, ..self })
    }
    /// The value if it is a whole number; the nearest `i128` for one beyond its range.
    pub fn whole(self) -> Ev<Option<i128>> {
        if self.m == 0 {
            return Ok(Some(0));
        }
        if self.e >= 0 {
            return Ok(Some(self.at(0).unwrap_or(if self.m < 0 { i128::MIN } else { i128::MAX })));
        }
        let unit = 10i128.checked_pow(self.e.unsigned_abs());
        Ok(unit.filter(|u| self.m % u == 0).map(|u| self.m / u))
    }
}

/// As Python writes an `int` or a `Decimal`.
impl std::fmt::Display for Num {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let digits = self.m.unsigned_abs().to_string();
        let sign = if self.m < 0 { "-" } else { "" };
        if self.e == 0 {
            return write!(f, "{sign}{digits}");
        }
        let point = digits.len() as i64 + i64::from(self.e);
        if self.e < 0 && point > -6 {
            return if point <= 0 {
                write!(f, "{sign}0.{}{digits}", "0".repeat(point.unsigned_abs() as usize))
            } else {
                let (a, b) = digits.split_at(point as usize);
                write!(f, "{sign}{a}.{b}")
            };
        }
        let (a, b) = digits.split_at(1);
        let dot = if b.is_empty() { "" } else { "." };
        write!(f, "{sign}{a}{dot}{b}E{:+}", point - 1)
    }
}

/// A value during evaluation; JSON numbers are decoded only where a number is needed.
#[derive(Debug, Clone)]
pub enum V<'a> {
    Null,
    Bool(bool),
    Num(Num),
    Int(&'a PyInt),
    Dec(&'a str),
    Str(Cow<'a, str>),
    List(&'a [PyVal]),
    Dict(&'a [(String, PyVal)]),
}

impl<'a> From<&'a PyVal> for V<'a> {
    fn from(v: &'a PyVal) -> Self {
        match v {
            PyVal::Null => V::Null,
            PyVal::Bool(b) => V::Bool(*b),
            PyVal::Int(i) => V::Int(i),
            PyVal::Float(t) => V::Dec(t),
            PyVal::Str(s) => V::Str(Cow::Borrowed(s)),
            PyVal::List(xs) => V::List(xs),
            PyVal::Dict(ps) => V::Dict(ps),
        }
    }
}

impl V<'_> {
    pub fn kind(&self) -> &'static str {
        match self {
            V::Null => "null",
            V::Bool(_) => "bool",
            V::Num(_) | V::Int(_) | V::Dec(_) => "number",
            V::Str(_) => "string",
            V::List(_) => "array",
            V::Dict(_) => "object",
        }
    }
    pub fn num(&self) -> Ev<Option<Num>> {
        Ok(match self {
            V::Num(n) => Some(*n),
            V::Int(i) => Some(Num::py_int(i)?),
            V::Dec(t) => Some(Num::decimal(t)?),
            _ => None,
        })
    }
    pub fn truth(&self, what: &str) -> Ev<bool> {
        match self {
            V::Bool(b) => Ok(*b),
            _ => Err(Fault::Type(format!("{what} must be a boolean, got {}", self.kind()))),
        }
    }
    /// Equality of scalars of one kind; `null` compares with any scalar.
    pub fn same(&self, other: &V<'_>) -> Ev<bool> {
        let (a, b) = (self.kind(), other.kind());
        let nested = |k: &str| k == "array" || k == "object";
        let null = a == "null" || b == "null";
        if nested(a) || nested(b) {
            let note = if null { "" } else { " (only scalars are comparable)" };
            return Err(Fault::Type(format!("cannot compare {a} with {b}{note}")));
        }
        if null {
            return Ok(a == b);
        }
        if a != b {
            return Err(Fault::Type(format!("cannot compare {a} with {b}")));
        }
        Ok(match (self, other) {
            (V::Bool(x), V::Bool(y)) => x == y,
            (V::Str(x), V::Str(y)) => x == y,
            (V::Int(x), V::Int(y)) => x == y,
            _ => matches!((self.num()?, other.num()?), (Some(x), Some(y)) if x.compare(y) == Ordering::Equal),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decimals_are_exact_and_print_as_python() {
        let d = |t: &str| Num::decimal(t).unwrap();
        for (text, shown) in [("1.50", "1.50"), ("1e2", "1E+2"), ("0.000001", "0.000001"), ("0.0000001", "1E-7"),
                              ("-12.5e-3", "-0.0125"), ("1.5e3", "1.5E+3"), ("0.00", "0.00")] {
            assert_eq!(d(text).to_string(), shown, "{text}");
        }
        let sum = Num::arith('+', d("0.1"), d("0.2")).unwrap();
        assert_eq!(sum.compare(d("0.3")), Ordering::Equal);
        assert_eq!(d("2.0").whole().unwrap(), Some(2));
        assert_eq!(d("2.5").whole().unwrap(), None);
        assert_eq!(d("1e900").compare(Num::int(5)), Ordering::Greater);
        assert_eq!(d("-1e900").compare(Num::int(5)), Ordering::Less);
        assert_eq!(d("1e-900").compare(Num::int(0)), Ordering::Greater);
        assert_eq!(d("-1e900").compare(d("-1e899")), Ordering::Less);
        assert_eq!((d("1e39").whole().unwrap(), d("-1e39").whole().unwrap()), (Some(i128::MAX), Some(i128::MIN)));
    }

    #[test]
    fn numbers_without_a_common_scale_compare_by_their_digits() {
        let d = |t: &str| Num::decimal(t).unwrap();
        let zeros = |n: usize| "0".repeat(n);
        let ordered = [format!("1.5{}", zeros(37)), "2".into(), format!("1.5{}e1", zeros(37)), "15.1".into(), "1e39".into(),
                       "15e38".into(), "2e39".into()];
        for (i, a) in ordered.iter().enumerate() {
            for (j, b) in ordered.iter().enumerate() {
                assert_eq!(d(a).compare(d(b)), i.cmp(&j), "{a} {b}");
                let (a, b) = (format!("-{a}"), format!("-{b}"));
                assert_eq!(d(&a).compare(d(&b)), j.cmp(&i), "{a} {b}");
            }
        }
        assert_eq!(d(&format!("1.5{}", zeros(37))).compare(d("1.5")), Ordering::Equal);
        assert_eq!(d(&format!("9{}", zeros(37))).compare(d("9e37")), Ordering::Equal);
    }
}
