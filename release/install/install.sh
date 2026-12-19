#!/bin/sh
# Install the wasiverse command on Linux or macOS, without root.
#
#   curl -LsSf https://github.com/ClayGendron/wasiverse/releases/download/wasiverse-v<version>/install.sh | sh
#   sh install.sh --help
#
# The script works out which archive this machine needs, downloads it and the release's SHA256SUMS,
# checks the archive's SHA-256 against both that file and the digests written into this script,
# and only then unpacks the one file `wasiverse` and moves it into place. It edits no shell file.
#
# The whole script is the function `main`, called on its last line inside braces: a download cut
# short defines an unfinished function, or leaves the braces open, and runs nothing.

main() {
    set -eu

    # The release this script installs and its archives' SHA-256 digests, one `<digest>  <name>`
    # line each, written in when the release is made. A copy where they are empty names no release.
    # release data begins
    own_version=''
    own_sums=''
    # release data ends

    github='https://github.com/ClayGendron/wasiverse/releases/download'
    glibc_floor_major=2
    glibc_floor_minor=28
    # The largest download each file may be: the archive well above any build of the command,
    # SHA256SUMS a list of names. A larger body is refused before it fills the disk.
    archive_limit=536870912
    sums_limit=1048576
    tmp=''
    partial=''
    nl='
'
    cr=$(printf '\r')
    bom=$(printf '\357\273\277')

    say() {
        printf '%s\n' "$*"
    }

    fail() {
        printf 'error: %s\n' "$*" >&2
        exit 1
    }

    usage_fail() {
        printf 'error: %s\n' "$*" >&2
        printf "Run 'install.sh --help' for the options.\n" >&2
        exit 2
    }

    have() {
        command -v "$1" >/dev/null 2>&1
    }

    cleanup() {
        if [ -n "$partial" ]; then
            rm -f "$partial"
        fi
        if [ -n "$tmp" ]; then
            rm -rf "$tmp"
        fi
    }

    usage() {
        say 'Install the wasiverse command from a release archive, checked against its SHA-256.'
        say ''
        say 'usage: install.sh [options]'
        say ''
        say '  --version <v>               install release wasiverse-v<v> (default: this script'"'"'s own)'
        say '  --to <folder>               install into <folder> (or set WASIVERSE_INSTALL_DIR)'
        say '  --base-url <url>            download from a mirror laid out as <url>/wasiverse-v<v>/<file>'
        say '                              (or set WASIVERSE_INSTALL_BASE_URL); https://, or http://'
        say '                              to 127.0.0.1, localhost or [::1]'
        say '  --allow-unverified-mirror   with --base-url, install a version other than this'
        say '                              script'"'"'s own, checked against the mirror'"'"'s SHA256SUMS only'
        say '  --print-target              print the archive target for this machine and stop'
        say '  -h, --help                  print this help'
        say ''
        say 'The default folder is ~/.local/bin.'
    }

    contract() {
        say 'wasiverse publishes archives for:' >&2
        say '  Linux x86-64 and aarch64, with glibc 2.28 or later' >&2
        say '  macOS x86-64 and aarch64' >&2
        say '  Windows x86-64 and aarch64, through install.ps1' >&2
        say 'On any other platform, build the command from source: cargo install wasiverse' >&2
    }

    refuse_platform() {
        printf 'error: %s\n' "$*" >&2
        contract
        exit 1
    }

    # Work out the release target of this machine: from `uname -s` and `uname -m`; on Linux,
    # the C library from musl's loader, else from `ldd --version`, else from `getconf`. Sets
    # `target`, or refuses. Android says so through `uname -o`, and this release has no build
    # for it: it is refused before its C library is read as Linux's. A Linux system with musl
    # is refused too: this release has no build for it either.
    detect() {
        d_os=$(uname -s 2>/dev/null || true)
        d_machine=$(uname -m 2>/dev/null || true)
        case $d_machine in
            x86_64 | amd64) d_arch=x86_64 ;;
            aarch64 | arm64) d_arch=aarch64 ;;
            *) d_arch='' ;;
        esac
        case $d_os in
            Linux)
                d_kernel_os=$(uname -o 2>/dev/null || true)
                if [ "$d_kernel_os" = Android ]; then
                    fail 'this release of wasiverse has no build for Android.'
                fi
                if [ -z "$d_arch" ]; then
                    refuse_platform "wasiverse publishes no archive for Linux on $d_machine."
                fi
                detect_libc
                if [ "$d_libc" = musl ]; then
                    fail 'this release of wasiverse has no build for musl Linux.'
                fi
                check_glibc
                target="$d_arch-unknown-linux-gnu"
                ;;
            Darwin)
                if [ "$d_arch" = x86_64 ]; then
                    # A shell under Rosetta 2 reports x86_64 on an arm64 Mac; the arm64 build
                    # is the one that machine runs natively.
                    d_translated=$(sysctl -n sysctl.proc_translated 2>/dev/null || true)
                    if [ "$d_translated" = 1 ]; then
                        d_arch=aarch64
                    fi
                fi
                if [ -z "$d_arch" ]; then
                    refuse_platform "wasiverse publishes no archive for macOS on $d_machine."
                fi
                target="$d_arch-apple-darwin"
                ;;
            MINGW* | MSYS* | CYGWIN* | Windows_NT)
                fail 'on Windows, install with install.ps1 from the same release.'
                ;;
            *)
                refuse_platform "wasiverse publishes no archive for ${d_os:-this system} on ${d_machine:-this processor}."
                ;;
        esac
    }

    detect_libc() {
        d_libc=''
        d_glibc=''
        for d_loader in /lib/ld-musl-*.so.1; do
            if [ -e "$d_loader" ]; then
                d_libc=musl
            fi
        done
        if [ -n "$d_libc" ]; then
            return 0
        fi
        d_ldd=$(ldd --version 2>&1 || true)
        case $d_ldd in
            *musl*)
                d_libc=musl
                return 0
                ;;
            *GLIBC* | *'GNU libc'* | *'GNU C Library'*)
                d_libc=gnu
                d_first=${d_ldd%%"$nl"*}
                d_glibc=${d_first##* }
                return 0
                ;;
        esac
        d_conf=$(getconf GNU_LIBC_VERSION 2>/dev/null || true)
        case $d_conf in
            'glibc '*)
                d_libc=gnu
                d_glibc=${d_conf#glibc }
                return 0
                ;;
        esac
        refuse_platform 'could not tell which C library this Linux system uses (no musl loader, and neither ldd nor getconf names glibc).'
    }

    check_glibc() {
        d_major=${d_glibc%%.*}
        d_rest=${d_glibc#*.}
        d_minor=${d_rest%%[!0-9]*}
        case $d_major$d_minor in
            '' | *[!0-9]*)
                fail "could not read glibc's version from '$d_glibc'."
                ;;
        esac
        if [ "$d_glibc" = "$d_major" ] || [ -z "$d_minor" ]; then
            fail "could not read glibc's version from '$d_glibc'."
        fi
        if [ "$d_major" -lt "$glibc_floor_major" ] ||
            { [ "$d_major" -eq "$glibc_floor_major" ] && [ "$d_minor" -lt "$glibc_floor_minor" ]; }; then
            printf 'error: this system has glibc %s; the Linux archive needs glibc %s.%s or later.\n' \
                "$d_glibc" "$glibc_floor_major" "$glibc_floor_minor" >&2
            say 'Build the command from source instead: cargo install wasiverse' >&2
            exit 1
        fi
    }

    # The command's rule for a download address: https://, or plain http to a loopback host,
    # with or without a port, and never with a user part before an `@`.
    check_base_url() {
        case $1 in
            https://*)
                return 0
                ;;
            http://*)
                b_authority=${1#http://}
                b_authority=${b_authority%%/*}
                case $b_authority in
                    *@*) ;;
                    127.0.0.1 | 127.0.0.1:* | localhost | localhost:* | '[::1]' | '[::1]:'*)
                        return 0
                        ;;
                esac
                ;;
        esac
        usage_fail "refusing the mirror '$1': it must be https://, or http:// to 127.0.0.1, localhost or [::1]."
    }

    # `$1` in lower case, in `lowered`.
    lower() {
        lowered=$(printf '%s' "$1" | tr 'ABCDEF' 'abcdef')
    }

    # The digest one sums file gives `$2`, from file `$1`, in `found`, in lower case; empty when
    # it has no line for it. A byte-order mark and a carriage return are dropped, and a `*`
    # before the name. A digest that is not 64 hex digits, and two lines that disagree, are
    # refused.
    sum_for() {
        found=''
        while IFS= read -r s_line || [ -n "$s_line" ]; do
            s_line=${s_line#"$bom"}
            s_line=${s_line%"$cr"}
            s_digest=${s_line%% *}
            s_name=${s_line#* }
            s_name=${s_name# }
            s_name=${s_name#\*}
            if [ "$s_name" = "$2" ] && [ "$s_digest" != "$s_line" ]; then
                lower "$s_digest"
                s_digest=$lowered
                case $s_digest in
                    *[!0-9a-f]*)
                        fail "$3 gives '$s_digest' for $2, which is not a SHA-256 of 64 hex digits; nothing was installed."
                        ;;
                esac
                if [ ${#s_digest} -ne 64 ]; then
                    fail "$3 gives '$s_digest' for $2, which is not a SHA-256 of 64 hex digits; nothing was installed."
                fi
                if [ -n "$found" ] && [ "$found" != "$s_digest" ]; then
                    fail "$3 gives two different digests for $2: $found and $s_digest; nothing was installed."
                fi
                found=$s_digest
            fi
        done <"$1"
    }

    want_version=''
    version_given=0
    base_url=${WASIVERSE_INSTALL_BASE_URL:-}
    install_dir=${WASIVERSE_INSTALL_DIR:-}
    allow_unverified=0
    print_target=0
    while [ $# -gt 0 ]; do
        case $1 in
            -h | --help)
                usage
                exit 0
                ;;
            --version | --to | --base-url)
                if [ $# -lt 2 ]; then
                    usage_fail "$1 needs a value."
                fi
                case $1 in
                    --version)
                        want_version=$2
                        version_given=1
                        ;;
                    --to) install_dir=$2 ;;
                    --base-url) base_url=$2 ;;
                esac
                shift 2
                ;;
            --version=*)
                want_version=${1#*=}
                version_given=1
                shift
                ;;
            --to=*)
                install_dir=${1#*=}
                shift
                ;;
            --base-url=*)
                base_url=${1#*=}
                shift
                ;;
            --allow-unverified-mirror)
                allow_unverified=1
                shift
                ;;
            --print-target)
                print_target=1
                shift
                ;;
            *)
                usage_fail "unknown option '$1'."
                ;;
        esac
    done

    detect
    if [ "$print_target" = 1 ]; then
        say "$target"
        exit 0
    fi

    if [ "$version_given" = 1 ] && [ -z "$want_version" ]; then
        usage_fail '--version needs a value.'
    fi
    version=${want_version#v}
    if [ -z "$version" ]; then
        version=$own_version
    fi
    if [ -z "$version" ]; then
        usage_fail 'this copy of install.sh names no release; download install.sh from a release, or give --version <v>.'
    fi
    case $version in
        *[!0-9A-Za-z.+-]* | [!0-9A-Za-z]*)
            usage_fail "'$version' is not a version."
            ;;
    esac
    if [ -n "$own_version" ] && [ "$version" = "$own_version" ]; then
        own=1
    else
        own=0
    fi

    if [ -n "$base_url" ]; then
        check_base_url "$base_url"
        if [ "$own" = 0 ] && [ "$allow_unverified" = 0 ]; then
            usage_fail "with a mirror, version $version can be checked only against the mirror's own SHA256SUMS. Run the install.sh of release wasiverse-v$version, or add --allow-unverified-mirror."
        fi
        base=$base_url
    else
        base=$github
    fi
    while [ "${base%/}" != "$base" ]; do
        base=${base%/}
    done
    host=${base#*://}
    host=${host%%/*}

    if [ -n "$install_dir" ]; then
        dir=$install_dir
    else
        if [ -z "${HOME:-}" ]; then
            fail 'HOME is empty, so ~/.local/bin is unknown; give --to <folder> or set WASIVERSE_INSTALL_DIR.'
        fi
        dir=$HOME/.local/bin
    fi
    if [ -d "$dir/wasiverse" ]; then
        fail "$dir/wasiverse is a folder; nothing was installed."
    fi

    for tool in curl tar mktemp tr; do
        if ! have "$tool"; then
            fail "$tool is not installed; nothing was installed."
        fi
    done
    if have sha256sum; then
        hash_tool=sha256sum
    elif have shasum; then
        hash_tool=shasum
    else
        fail 'neither sha256sum nor shasum is installed, so the archive cannot be checked; nothing was installed.'
    fi

    archive="wasiverse-$version-$target.tar.gz"
    tag="wasiverse-v$version"
    url="$base/$tag/$archive"
    sums_url="$base/$tag/SHA256SUMS"
    case $base in
        https://*) https=1 ;;
        *) https=0 ;;
    esac

    # Download `$1` into `$2`, at most `$3` bytes: over https only, with TLS 1.2 or later, and
    # from a loopback mirror over http, redirected only to https.
    fetch() {
        f_status=0
        if [ "$https" = 1 ]; then
            curl -fsSL --globoff --proto '=https' --proto-redir '=https' --tlsv1.2 \
                --max-filesize "$3" -o "$2" "$1" || f_status=$?
        else
            curl -fsSL --globoff --proto '=http,https' --proto-redir '=https' \
                --max-filesize "$3" -o "$2" "$1" || f_status=$?
        fi
        if [ "$f_status" = 63 ]; then
            fail "$1 is larger than $3 bytes; nothing was installed."
        fi
        if [ "$f_status" != 0 ]; then
            fail "could not download $1; nothing was installed."
        fi
    }

    trap cleanup EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
    tmp=$(mktemp -d 2>/dev/null || mktemp -d -t wasiverse.XXXXXXXX 2>/dev/null) ||
        fail 'could not make a temporary folder; nothing was installed.'
    if [ -z "$tmp" ] || [ ! -d "$tmp" ]; then
        fail 'could not make a temporary folder; nothing was installed.'
    fi

    say "target: $target"
    say "from: $url"
    fetch "$url" "$tmp/$archive" "$archive_limit"
    fetch "$sums_url" "$tmp/SHA256SUMS" "$sums_limit"

    if [ "$hash_tool" = sha256sum ]; then
        h_out=$(sha256sum "$tmp/$archive")
    else
        h_out=$(shasum -a 256 "$tmp/$archive")
    fi
    lower "${h_out%% *}"
    actual=$lowered
    case $actual in
        *[!0-9a-f]* | '')
            fail "could not read the SHA-256 of $archive from $hash_tool."
            ;;
    esac

    sum_for "$tmp/SHA256SUMS" "$archive" "SHA256SUMS from $host"
    from_sums=$found
    if [ -z "$from_sums" ]; then
        fail "SHA256SUMS from $host has no line for $archive, whose SHA-256 is $actual; nothing was installed."
    fi
    if [ "$own" = 1 ]; then
        printf '%s\n' "$own_sums" >"$tmp/own-sums"
        sum_for "$tmp/own-sums" "$archive" 'this script'
        from_script=$found
        if [ -z "$from_script" ]; then
            fail "this script carries no digest for $archive, whose SHA-256 is $actual; nothing was installed."
        fi
        if [ "$from_sums" != "$from_script" ]; then
            fail "SHA256SUMS from $host gives $from_sums for $archive, and this script gives $from_script; nothing was installed."
        fi
        checked="verified against this script's digests"
    else
        from_script=$from_sums
        checked="checked against SHA256SUMS from $host only (not verified by this script's digests)"
    fi
    if [ "$actual" != "$from_script" ]; then
        fail "$archive has SHA-256 $actual, but the release gives $from_script; nothing was installed."
    fi
    say "sha256: $actual, $checked"

    mkdir "$tmp/unpacked"
    if ! tar -xzf "$tmp/$archive" -C "$tmp/unpacked" wasiverse; then
        fail "could not unpack wasiverse from $archive; nothing was installed."
    fi
    if [ ! -f "$tmp/unpacked/wasiverse" ] || [ -L "$tmp/unpacked/wasiverse" ]; then
        fail "$archive holds no file named wasiverse; nothing was installed."
    fi

    if ! mkdir -p "$dir"; then
        fail "could not make the folder $dir; nothing was installed."
    fi
    # The new file is written beside its target and renamed over it, so a wasiverse that is
    # running keeps its own file and the folder never holds half a binary.
    partial="$dir/.wasiverse.install.$$"
    cp "$tmp/unpacked/wasiverse" "$partial" ||
        fail "could not write into $dir; nothing was installed."
    chmod 755 "$partial" ||
        fail "could not make $partial executable; nothing was installed."
    mv -f "$partial" "$dir/wasiverse" ||
        fail "could not move wasiverse into place in $dir; nothing was installed."
    partial=''
    say "installed: $dir/wasiverse"

    case ":${PATH:-}:" in
        *":$dir:"*) ;;
        *)
            # The folder in single quotes, each quote in its name written '\'', so the line
            # runs nothing from the name when it is pasted.
            q_rest=$dir
            q_out=''
            while :; do
                case $q_rest in
                    *\'*)
                        q_out=$q_out${q_rest%%\'*}"'\''"
                        q_rest=${q_rest#*\'}
                        ;;
                    *)
                        q_out=$q_out$q_rest
                        break
                        ;;
                esac
            done
            say "$dir is not on PATH. To add it, put this line in your shell's startup file:"
            say "  export PATH='$q_out':\"\$PATH\""
            ;;
    esac
}

{ main "$@"; }
