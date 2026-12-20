#![forbid(unsafe_code)]
//! The words of a refused write, and the one way an enum of words is given its words.

use core::fmt;
use core::str::FromStr;
use serde::{Deserialize, Deserializer, Serialize, Serializer};

/// Give an enum of words its `as_str`, its `Display`, and `ALL`, every case that is a word, in
/// order, from one list. A case that carries text follows the list as a pattern and its text.
/// The match is the list, so a new case that is a word and is not listed fails to compile.
#[doc(hidden)]
#[macro_export]
macro_rules! words {
    ($ty:ident { $($case:ident => $word:literal),+ $(,)? } $(, $other:pat => $text:expr)* $(,)?) => {
        impl $ty {
            /// Every case that is a word, in order, for the tests that hold the pages to them.
            #[doc(hidden)]
            pub const ALL: &'static [$ty] = &[$($ty::$case),+];

            /// The word for this case, as Python and Node give it, or the text a case carries.
            pub fn as_str(&self) -> &str {
                match self {
                    $($ty::$case => $word,)+
                    $($other => $text,)*
                }
            }
        }

        impl ::core::fmt::Display for $ty {
            fn fmt(&self, f: &mut ::core::fmt::Formatter<'_>) -> ::core::fmt::Result {
                f.write_str(self.as_str())
            }
        }
    };
}

/// Where a write was refused, as [`crate::RefusedWrite::at`] gives it.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum RefusedAt {
    /// `call`: at the program's own call, such as a write or a rename.
    Call,
    /// `close`: at the close of a file, which hands its writes over.
    Close,
    /// `sync`: at a sync of a file, which hands its writes over.
    Sync,
    /// `end`: at the end of a run or a turn, which hands over the writes of the files still
    /// open, or throws them away at a stop.
    End,
}

words!(RefusedAt {
    Call => "call",
    Close => "close",
    Sync => "sync",
    End => "end",
});

/// Why a write was refused, as [`crate::RefusedWrite::cause`] gives it.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
#[non_exhaustive]
pub enum RefusedCause {
    /// `read-only`: the grant or the mount is read-only.
    ReadOnly,
    /// `denied`: the folder or the provider said no, or had no room.
    Denied,
    /// `fault`: the caller's code that serves the mount failed or answered wrongly.
    Fault,
    /// `limit`: a limit of the run's, either the bytes a mount may hold for its open files or
    /// the file calls a run or a turn may make.
    Limit,
    /// `stopped`: a stop threw the write away.
    Stopped,
}

words!(RefusedCause {
    ReadOnly => "read-only",
    Denied => "denied",
    Fault => "fault",
    Limit => "limit",
    Stopped => "stopped",
});

/// Text that is none of the words of the enum it was parsed as, such as `"bogus"` parsed as a
/// [`RefusedAt`]. Only the library makes one, so it may gain a field.
#[derive(Debug, Clone, PartialEq, Eq)]
#[non_exhaustive]
pub struct UnknownWord {
    /// The name of the enum whose words were read, such as `RefusedAt`.
    pub set: &'static str,
    /// The text that is none of them.
    pub word: String,
}

impl fmt::Display for UnknownWord {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{:?} is not a word of {}", self.word, self.set)
    }
}

impl std::error::Error for UnknownWord {}

/// The case of `all` whose word is `word`, or the refusal that names `set`. The front door's
/// enums of words parse through it too, which is why it is public.
#[doc(hidden)]
pub fn parse_word<T: Clone>(
    set: &'static str,
    all: &[T],
    word_of: fn(&T) -> &str,
    word: &str,
) -> Result<T, UnknownWord> {
    all.iter()
        .find(|case| word_of(case) == word)
        .cloned()
        .ok_or_else(|| UnknownWord {
            set,
            word: word.to_string(),
        })
}

/// Each word gives back its case, and any other text is refused.
impl FromStr for RefusedAt {
    type Err = UnknownWord;

    fn from_str(word: &str) -> Result<Self, UnknownWord> {
        parse_word("RefusedAt", Self::ALL, Self::as_str, word)
    }
}

/// Each word gives back its case, and any other text is refused.
impl FromStr for RefusedCause {
    type Err = UnknownWord;

    fn from_str(word: &str) -> Result<Self, UnknownWord> {
        parse_word("RefusedCause", Self::ALL, Self::as_str, word)
    }
}

/// A word of `T` as its text, and back.
macro_rules! word_serde {
    ($ty:ident) => {
        impl Serialize for $ty {
            fn serialize<S: Serializer>(&self, s: S) -> Result<S::Ok, S::Error> {
                s.serialize_str(self.as_str())
            }
        }

        impl<'de> Deserialize<'de> for $ty {
            fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
                let word = String::deserialize(d)?;
                $ty::ALL
                    .iter()
                    .find(|w| w.as_str() == word)
                    .copied()
                    .ok_or_else(|| serde::de::Error::custom(format!("not a word: {word}")))
            }
        }
    };
}

word_serde!(RefusedAt);
word_serde!(RefusedCause);
