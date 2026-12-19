"use strict";

// Which native package serves this machine, and what to say when none does. The addon loader and
// the `wasiverse` command both resolve through here, so they agree on every platform.

const fs = require("node:fs");
const path = require("node:path");

const SITE = "https://claygendron.github.io/wasiverse";
const INSTALL_PAGE = `${SITE}/install/`;
const { ERROR_CODES } = require("./errors.cjs");

const UNSUPPORTED = ERROR_CODES.UNSUPPORTED_PLATFORM;
const MISSING = ERROR_CODES.NATIVE_PACKAGE_MISSING;

// Every published platform: Node's names, the libc where it matters, and the package's folder.
const PLATFORMS = [
  { platform: "linux", arch: "x64", libc: "glibc", key: "linux-x86_64" },
  { platform: "linux", arch: "arm64", libc: "glibc", key: "linux-aarch64" },
  { platform: "linux", arch: "x64", libc: "musl", key: "linux-x86_64-musl" },
  { platform: "linux", arch: "arm64", libc: "musl", key: "linux-aarch64-musl" },
  { platform: "darwin", arch: "x64", libc: null, key: "macos-x86_64" },
  { platform: "darwin", arch: "arm64", libc: null, key: "macos-aarch64" },
  { platform: "win32", arch: "x64", libc: null, key: "windows-x86_64" },
  { platform: "win32", arch: "arm64", libc: null, key: "windows-aarch64" },
];

// Android has no package in this release. Its names stay for the message that says so.
const OS_NAMES = { linux: "Linux", darwin: "macOS", win32: "Windows", android: "Android" };
const ARCH_NAMES = { x64: "x86-64", arm64: "aarch64" };
const LIBC_NAMES = { darwin: "libSystem", win32: "MSVC runtime", android: "Bionic" };
const MUSL_LOADER_ARCH = { x64: "x86_64", arm64: "aarch64" };

function packageName(key) {
  return `@wasiverse/native-${key}`;
}

function describe(p) {
  const os = OS_NAMES[p.platform] || p.platform;
  const arch = ARCH_NAMES[p.arch] || p.arch;
  return { os, arch };
}

function rowLabel(row) {
  const { os, arch } = describe(row);
  return row.libc ? `${os} ${arch} (${row.libc})` : `${os} ${arch}`;
}

function supportedList() {
  return PLATFORMS.map(rowLabel).join(", ");
}

// The C library of a Linux machine: glibc when Node's report names its version, musl when musl's
// loader is present, else unknown. Elsewhere, the platform's own runtime.
function detectLibc(platform, arch, probe = defaultProbe) {
  if (platform !== "linux") return LIBC_NAMES[platform] || "unknown libc";
  if (probe.glibcVersion()) return "glibc";
  const loaderArch = MUSL_LOADER_ARCH[arch] || arch;
  if (probe.exists(`/lib/ld-musl-${loaderArch}.so.1`)) return "musl";
  return "unknown libc";
}

const defaultProbe = {
  glibcVersion() {
    try {
      const report = process.report && process.report.getReport();
      const header = report && (typeof report === "string" ? JSON.parse(report) : report).header;
      return (header && header.glibcVersionRuntime) || null;
    } catch {
      return null;
    }
  },
  exists(file) {
    return fs.existsSync(file);
  },
};

function currentPlatform(probe = defaultProbe) {
  const platform = process.platform;
  const arch = process.arch;
  return { platform, arch, libc: detectLibc(platform, arch, probe) };
}

function rowFor(p) {
  return (
    PLATFORMS.find(
      (row) => row.platform === p.platform && row.arch === p.arch && (!row.libc || row.libc === p.libc)
    ) || null
  );
}

// The one message for a machine whose native package cannot be loaded: an unsupported platform is
// told which are supported; a supported one missing its package is told which to install.
function nativePackageProblem(p) {
  const row = rowFor(p);
  if (row === null) {
    const { os, arch } = describe(p);
    return {
      code: UNSUPPORTED,
      message:
        `wasiverse has no native package for ${os} ${arch} (${p.libc}). ` +
        `Supported: ${supportedList()}. See ${INSTALL_PAGE}`,
    };
  }
  const pkg = packageName(row.key);
  return {
    code: MISSING,
    message:
      `wasiverse needs ${pkg} on ${rowLabel(row)}, and it is not installed. ` +
      `Install it with 'npm install ${pkg}', or reinstall wasiverse with optional dependencies. ` +
      `See ${INSTALL_PAGE}`,
  };
}

function platformError(p, cause) {
  const problem = nativePackageProblem(p);
  const err = new Error(problem.message, cause === undefined ? undefined : { cause });
  err.code = problem.code;
  return err;
}

// The folder of this machine's native package, or an error that says what to do.
function nativePackageDir(p = currentPlatform(), resolve = require.resolve) {
  const row = rowFor(p);
  if (row === null) throw platformError(p);
  try {
    return path.dirname(resolve(`${packageName(row.key)}/package.json`));
  } catch (cause) {
    throw platformError(p, cause);
  }
}

module.exports = {
  PLATFORMS,
  INSTALL_PAGE,
  UNSUPPORTED,
  MISSING,
  packageName,
  supportedList,
  detectLibc,
  currentPlatform,
  rowFor,
  nativePackageProblem,
  platformError,
  nativePackageDir,
};
