//! The random numbers of Python's `random.Random(seed)` (MT19937), so that a seed names the same sequence of
//! requests as before the port and saved commands keep their meaning.
const N: usize = 624;

pub struct Random {
    state: [u32; N],
    at: usize,
}

impl Random {
    pub fn new(seed: i64) -> Self {
        let n = seed.unsigned_abs();
        let key = [n as u32, (n >> 32) as u32];
        let key = if key[1] == 0 { &key[..1] } else { &key[..] };
        let mut s = [0u32; N];
        s[0] = 19_650_218;
        for i in 1..N {
            s[i] = 1_812_433_253u32.wrapping_mul(s[i - 1] ^ (s[i - 1] >> 30)).wrapping_add(i as u32);
        }
        let (mut i, mut j) = (1, 0);
        for _ in 0..N {
            let mix = (s[i - 1] ^ (s[i - 1] >> 30)).wrapping_mul(1_664_525);
            s[i] = (s[i] ^ mix).wrapping_add(key[j]).wrapping_add(j as u32);
            i += 1;
            j = (j + 1) % key.len();
            if i == N {
                s[0] = s[N - 1];
                i = 1;
            }
        }
        for _ in 0..N - 1 {
            let mix = (s[i - 1] ^ (s[i - 1] >> 30)).wrapping_mul(1_566_083_941);
            s[i] = (s[i] ^ mix).wrapping_sub(i as u32);
            i += 1;
            if i == N {
                s[0] = s[N - 1];
                i = 1;
            }
        }
        s[0] = 0x8000_0000;
        Random { state: s, at: N }
    }
    fn word(&mut self) -> u32 {
        if self.at == N {
            for k in 0..N {
                let y = (self.state[k] & 0x8000_0000) | (self.state[(k + 1) % N] & 0x7fff_ffff);
                let odd = if y & 1 == 1 { 0x9908_b0df } else { 0 };
                self.state[k] = self.state[(k + 397) % N] ^ (y >> 1) ^ odd;
            }
            self.at = 0;
        }
        let mut y = self.state[self.at];
        self.at += 1;
        y ^= y >> 11;
        y ^= (y << 7) & 0x9d2c_5680;
        y ^= (y << 15) & 0xefc6_0000;
        y ^ (y >> 18)
    }
    /// `random()`: uniform in [0, 1).
    pub fn unit(&mut self) -> f64 {
        let (a, b) = (self.word() >> 5, self.word() >> 6);
        (f64::from(a) * 67_108_864.0 + f64::from(b)) / 9_007_199_254_740_992.0
    }
    /// `choice(items)`; `items` must not be empty.
    pub fn choice<T: Copy>(&mut self, items: &[T]) -> T {
        let n = items.len() as u32;
        let bits = 32 - n.leading_zeros();
        loop {
            let r = self.word() >> (32 - bits);
            if r < n {
                return items[r as usize];
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::Random;

    /// Values printed by CPython 3.13: `r = random.Random(seed)`, then `random()` and four `choice(range(10))`.
    #[test]
    fn matches_cpython() {
        for (seed, unit, picks) in PYTHON {
            let mut r = Random::new(seed);
            assert_eq!(r.unit(), unit, "seed {seed}");
            let items: Vec<u32> = (0..10).collect();
            assert_eq!([(); 4].map(|()| r.choice(&items)), picks, "seed {seed}");
        }
    }
    const PYTHON: [(i64, f64, [u32; 4]); 5] = [
        (0, 0.8444218515250481, [6, 0, 4, 8]),
        (7, 0.32383276483316237, [2, 6, 0, 1]),
        (-42, 0.6394267984578837, [0, 4, 3, 3]),
        (20261222, 0.49389909891675343, [3, 1, 8, 3]),
        (1099511627781, 0.5043802970418443, [4, 0, 8, 0]),
    ];
}
