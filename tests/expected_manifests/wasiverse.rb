# The wasiverse command, from the release's archives. Written by the release.
class Wasiverse < Formula
  desc "Command-line programs compiled to WebAssembly, run in a sandbox for AI agents"
  homepage "https://claygendron.github.io/wasiverse/"
  version "1.2.3"
  license "Apache-2.0"

  livecheck do
    url "https://github.com/ClayGendron/wasiverse.git"
    strategy :git
    regex(/^wasiverse-v(\d+(?:\.\d+)*)$/)
  end

  on_macos do
    on_arm do
      url "https://github.com/ClayGendron/wasiverse/releases/download/wasiverse-v1.2.3/wasiverse-1.2.3-aarch64-apple-darwin.tar.gz"
      sha256 "93f04581541fd221e2fefbc7c219bc35279f287603e6118bd96bfb027e73ad6b"
    end
    on_intel do
      url "https://github.com/ClayGendron/wasiverse/releases/download/wasiverse-v1.2.3/wasiverse-1.2.3-x86_64-apple-darwin.tar.gz"
      sha256 "6be525a3051f7f3d7de4c65bee7845cc55b98666516a340afad9d006684e18d1"
    end
  end

  on_linux do
    on_arm do
      url "https://github.com/ClayGendron/wasiverse/releases/download/wasiverse-v1.2.3/wasiverse-1.2.3-aarch64-unknown-linux-gnu.tar.gz"
      sha256 "1469650c348ea851939d3421f73b1acaf1b3ef1128f24b1173d602b154a9bd3a"
    end
    on_intel do
      url "https://github.com/ClayGendron/wasiverse/releases/download/wasiverse-v1.2.3/wasiverse-1.2.3-x86_64-unknown-linux-gnu.tar.gz"
      sha256 "e30277d3f65b95b90c1cae6cbb6d2df7d285447eefd9d82d1993ae752794b3c2"
    end
  end

  def install
    bin.install "wasiverse"
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/wasiverse --version")
  end
end
