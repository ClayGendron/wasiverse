#![forbid(unsafe_code)]
//! The words of a refused write, and the one way an enum of words is given its words.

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
