# Sourced by the build scripts of the programs with Rust in them, with REPO_ROOT set. It reads the
# Rust version from guests/rust-toolchain.toml, and makes every rustup proxy (cargo, rustc,
# rustfmt, clippy) use it for the rest of the build. It installs nothing: when the version,
# rustfmt, clippy or the wasm32-wasip1 target is missing, it stops in one line that names the
# rustup command to run.
GUEST_RUST="$(sed -n 's/^channel = "\(.*\)"$/\1/p' "$REPO_ROOT/guests/rust-toolchain.toml")"
if [ -z "$GUEST_RUST" ]; then
  echo "guests/common/rust.sh: guests/rust-toolchain.toml names no channel" >&2
  exit 1
fi
guest_rust_missing() {
  echo "guests: Rust $GUEST_RUST $1; run: rustup toolchain install $GUEST_RUST --profile minimal --component rustfmt,clippy --target wasm32-wasip1" >&2
  exit 1
}
if ! command -v rustup >/dev/null 2>&1; then
  echo "guests: the Rust programs build with rustup's Rust $GUEST_RUST, and rustup is not on PATH" >&2
  exit 1
fi
rustup toolchain list | grep -q "^$GUEST_RUST-" || guest_rust_missing "is not installed"
guest_rust_parts="$(rustup component list --toolchain "$GUEST_RUST" --installed)"
for part in rustfmt clippy rust-std-wasm32-wasip1; do
  printf '%s\n' "$guest_rust_parts" | grep -q "^$part" || guest_rust_missing "has no $part"
done
export RUSTUP_TOOLCHAIN="$GUEST_RUST"
# Never let a proxy fetch a toolchain behind the build's back.
export RUSTUP_AUTO_INSTALL=0
case "$(rustc --version)" in
  "rustc $GUEST_RUST "*) ;;
  *) echo "guests: rustc is not Rust $GUEST_RUST: $(rustc --version)" >&2; exit 1 ;;
esac
