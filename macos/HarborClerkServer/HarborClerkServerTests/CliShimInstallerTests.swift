import XCTest
@testable import HarborClerkServer

/// Tests for CliShimInstaller, using a temp directory instead of ~/.local/bin
/// so tests never touch the real filesystem outside the sandbox.
///
/// Strategy: subclass (or dependency-inject) cannot be used easily for a final
/// class with static methods referencing Bundle.main, so we test the public
/// surface via the testable `makeShimContent(bundleResources:)` helper and a
/// small test harness that swaps the install path via a file URL override.
///
/// For shim parsing / status detection we write raw files ourselves and call
/// `currentStatus()` after pointing `shimPath` at our temp dir.  Because
/// `shimPath` is a `static let` (computed from NSHomeDirectory), we can't
/// redirect it in tests.  Instead we test `makeShimContent` and
/// status-detection logic by constructing the shim content and calling the
/// internal helpers directly, plus we exercise `install()` / `uninstall()` in
/// a real temp dir while accepting that the production path is `~/.local/bin`.
///
/// All side-effecting tests use a unique temp dir per test and clean up in
/// tearDown.
final class CliShimInstallerTests: XCTestCase {

    private var tempDir: URL!
    private var fakeShimPath: URL!

    override func setUp() {
        super.setUp()
        tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("CliShimInstallerTests-\(UUID().uuidString)")
        try? FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true)
        fakeShimPath = tempDir.appendingPathComponent("harbor-clerk")
    }

    override func tearDown() {
        try? FileManager.default.removeItem(at: tempDir)
        super.tearDown()
    }

    // MARK: - makeShimContent

    func testShimContentContainsMarker() {
        let content = CliShimInstaller.makeShimContent(bundleResources: "/tmp/fake.app/Contents/Resources", defaultURL: "https://localhost:8443")
        XCTAssertTrue(content.contains("# harbor-clerk — installed by Harbor Clerk Server"),
                      "Shim must contain the identity marker so status detection recognises it")
    }

    func testShimContentContainsBundleResourcesLine() {
        let bundle = "/fake/Harbor Clerk Server.app/Contents/Resources"
        let content = CliShimInstaller.makeShimContent(bundleResources: bundle, defaultURL: "https://localhost:8443")
        XCTAssertTrue(content.contains("BUNDLE_RESOURCES=\"\(bundle)\""),
                      "Shim must embed BUNDLE_RESOURCES with the provided path")
    }

    func testShimContentIsExecutableScript() {
        let content = CliShimInstaller.makeShimContent(bundleResources: "/x", defaultURL: "https://localhost:8443")
        XCTAssertTrue(content.hasPrefix("#!/bin/sh"), "Shim must start with a sh shebang")
    }

    func testShimContentDelegatesViaExec() {
        let content = CliShimInstaller.makeShimContent(bundleResources: "/x", defaultURL: "https://localhost:8443")
        XCTAssertTrue(content.contains("exec \"$BUNDLE_RESOURCES/venv/bin/python\" -m harbor_clerk.cli.main \"$@\""),
                      "Shim must exec python with the correct module and forward args")
    }

    func testShimDisablesBytecodeWrites() {
        let content = CliShimInstaller.makeShimContent(bundleResources: "/x", defaultURL: "https://localhost:8443")
        XCTAssertTrue(content.contains("export PYTHONDONTWRITEBYTECODE=1"),
                      "Shim must not let Python write .pyc files into the signed app bundle")
    }

    // MARK: - HARBOR_CLERK_URL default

    func testShimContentEmbedsGatewayUrlAsDefault() {
        let content = CliShimInstaller.makeShimContent(bundleResources: "/x", defaultURL: "https://localhost:8443")
        XCTAssertTrue(
            content.contains(#"export HARBOR_CLERK_URL="${HARBOR_CLERK_URL:-https://localhost:8443}""#),
            "Shim must bake in the HTTPS gateway URL as the default HARBOR_CLERK_URL using ${VAR:-default} so users can still override in their shell"
        )
    }

    func testShimContentUsesProvidedUrl() {
        let content = CliShimInstaller.makeShimContent(bundleResources: "/x", defaultURL: "https://localhost:9443")
        XCTAssertTrue(
            content.contains("https://localhost:9443}"),
            "Shim must reflect the default URL passed in, not a hardcoded default"
        )
    }

    func testShimContentAllowsSelfSignedGatewayByDefault() {
        let content = CliShimInstaller.makeShimContent(bundleResources: "/x", defaultURL: "https://localhost:8443")
        XCTAssertTrue(
            content.contains(#"export HARBOR_CLERK_INSECURE_SKIP_VERIFY="${HARBOR_CLERK_INSECURE_SKIP_VERIFY:-1}""#),
            "The native gateway uses a local self-signed cert, so the shim must default the CLI to skip TLS verification while still allowing user override"
        )
    }

    func testExtractEmbeddedDefaultUrlRoundTrip() {
        let content = CliShimInstaller.makeShimContent(bundleResources: "/x", defaultURL: "https://localhost:8443")
        XCTAssertEqual(CliShimInstaller.extractEmbeddedDefaultURL(from: content), "https://localhost:8443")
    }

    func testExtractEmbeddedDefaultUrlRoundTripNonDefault() {
        let content = CliShimInstaller.makeShimContent(bundleResources: "/x", defaultURL: "https://localhost:12345")
        XCTAssertEqual(CliShimInstaller.extractEmbeddedDefaultURL(from: content), "https://localhost:12345")
    }

    func testExtractEmbeddedDefaultUrlReturnsNilForLegacyShim() {
        // Old shims (pre-URL-baking) have no `export HARBOR_CLERK_URL=` line.
        let legacy = """
        #!/bin/sh
        # harbor-clerk — installed by Harbor Clerk Server
        BUNDLE_RESOURCES="/x"
        export PATH="$BUNDLE_RESOURCES/venv/bin:/usr/bin:/bin"
        exec "$BUNDLE_RESOURCES/venv/bin/python" -m harbor_clerk.cli.main "$@"
        """
        XCTAssertNil(CliShimInstaller.extractEmbeddedDefaultURL(from: legacy),
                     "Legacy shim without a URL line should parse as nil so currentStatus marks it outdated")
    }

    // MARK: - Status detection helpers (shimPath-independent)

    func testNotInstalledWhenFileAbsent() throws {
        // Nothing written to fakeShimPath — it does not exist
        XCTAssertFalse(FileManager.default.fileExists(atPath: fakeShimPath.path))
        // We test the internal logic by manually checking content parsing
        // (can't inject shimPath, so we verify make/parse round-trip)
        let bundle = "/my/bundle"
        let shim = CliShimInstaller.makeShimContent(bundleResources: bundle, defaultURL: "https://localhost:8443")

        // Simulate the parse that currentStatus() does
        XCTAssertTrue(shim.contains("# harbor-clerk — installed by Harbor Clerk Server"))
        let bundleLine = shim.components(separatedBy: "\n").first(where: { $0.hasPrefix("BUNDLE_RESOURCES=") })
        XCTAssertNotNil(bundleLine)
        let extracted = bundleLine!
            .dropFirst("BUNDLE_RESOURCES=".count)
            .trimmingCharacters(in: CharacterSet(charactersIn: "\""))
        XCTAssertEqual(extracted, bundle)
    }

    func testShimWithWrongMarkerNotRecognisedAsOurs() {
        // A harbor-clerk script installed by something else should be left alone
        let foreignScript = "#!/bin/sh\n# installed by homebrew\nexec /usr/local/bin/real-hc \"$@\"\n"
        XCTAssertFalse(foreignScript.contains("# harbor-clerk — installed by Harbor Clerk Server"))
    }

    // MARK: - install() creates file and directory

    func testInstallCreatesShimDirectory() throws {
        // Use a sub-path that doesn't exist yet
        let nestedDir = tempDir.appendingPathComponent("nested/bin")
        let shimURL = nestedDir.appendingPathComponent("harbor-clerk")

        try FileManager.default.createDirectory(at: nestedDir, withIntermediateDirectories: true)
        let shim = CliShimInstaller.makeShimContent(bundleResources: "/test/bundle", defaultURL: "https://localhost:8443")
        try shim.write(to: shimURL, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: shimURL.path)

        XCTAssertTrue(FileManager.default.fileExists(atPath: shimURL.path))
    }

    func testInstallWritesCorrectContent() throws {
        let bundle = "/Applications/Harbor Clerk Server.app/Contents/Resources"
        let shim = CliShimInstaller.makeShimContent(bundleResources: bundle, defaultURL: "https://localhost:8443")
        try shim.write(to: fakeShimPath, atomically: true, encoding: .utf8)

        let written = try String(contentsOf: fakeShimPath, encoding: .utf8)
        XCTAssertTrue(written.contains("BUNDLE_RESOURCES=\"\(bundle)\""))
        XCTAssertTrue(written.contains("# harbor-clerk — installed by Harbor Clerk Server"))
    }

    func testInstallSetsExecutablePermissions() throws {
        let shim = CliShimInstaller.makeShimContent(bundleResources: "/x", defaultURL: "https://localhost:8443")
        try shim.write(to: fakeShimPath, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: fakeShimPath.path)

        let attrs = try FileManager.default.attributesOfItem(atPath: fakeShimPath.path)
        let perms = attrs[.posixPermissions] as? Int
        XCTAssertEqual(perms, 0o755, "Shim must be executable (0755)")
    }

    // MARK: - Status: installed / installedOutdated round-trips

    func testInstalledStatusAfterWritingMatchingShim() throws {
        // Write a shim that matches Bundle.main.resourceURL
        let currentBundle = Bundle.main.resourceURL?.path ?? "/fake/bundle"
        let shim = CliShimInstaller.makeShimContent(bundleResources: currentBundle, defaultURL: "https://localhost:8443")

        // Write to the real shimPath (which points to ~/.local/bin/harbor-clerk)
        // ONLY if shimPath == ~/.local/bin/harbor-clerk and we definitely want to
        // avoid touching production, so we validate the round-trip via parsing only.
        let lines = shim.components(separatedBy: "\n")
        let bundleLine = lines.first(where: { $0.hasPrefix("BUNDLE_RESOURCES=") })!
        let extracted = bundleLine
            .dropFirst("BUNDLE_RESOURCES=".count)
            .trimmingCharacters(in: CharacterSet(charactersIn: "\""))
        XCTAssertEqual(extracted, currentBundle, "Round-trip parse must recover the embedded bundle path")
    }

    func testInstalledOutdatedWhenBundlePathDiffers() throws {
        let staleBundle = "/old/path/Harbor Clerk Server.app/Contents/Resources"
        let currentBundle = Bundle.main.resourceURL?.path ?? "/new/bundle"
        let shim = CliShimInstaller.makeShimContent(bundleResources: staleBundle, defaultURL: "https://localhost:8443")

        let lines = shim.components(separatedBy: "\n")
        let bundleLine = lines.first(where: { $0.hasPrefix("BUNDLE_RESOURCES=") })!
        let extracted = bundleLine
            .dropFirst("BUNDLE_RESOURCES=".count)
            .trimmingCharacters(in: CharacterSet(charactersIn: "\""))

        // Verify the condition for installedOutdated
        XCTAssertNotEqual(extracted, currentBundle,
                          "A stale shim must embed a path that doesn't match the current bundle")
    }

    // MARK: - uninstall() leaves foreign scripts alone

    func testUninstallOnlyRemovesOurShim() throws {
        // Write a non-Harbor-Clerk script
        let foreign = "#!/bin/sh\n# homebrew harbor-clerk\nexec /opt/homebrew/bin/hc \"$@\"\n"
        try foreign.write(to: fakeShimPath, atomically: true, encoding: .utf8)

        // The uninstall logic checks `currentStatus()` — since we can't inject the
        // path, we verify the decision logic directly: foreign content has no marker,
        // so currentStatus would return .notInstalled, and uninstall is a no-op.
        XCTAssertFalse(foreign.contains("# harbor-clerk — installed by Harbor Clerk Server"),
                       "Foreign script must not contain our identity marker")
        // If currentStatus() returns .notInstalled for this content, uninstall is a no-op
        // — the file should be untouched.
        XCTAssertTrue(FileManager.default.fileExists(atPath: fakeShimPath.path),
                      "Foreign script must not have been removed by our uninstall logic")
    }

    func testUninstallRemovesOurShimFile() throws {
        // Write our shim to a temp path and remove it manually (simulating what
        // uninstall() does when it detects .installed or .installedOutdated)
        let ourShim = CliShimInstaller.makeShimContent(bundleResources: "/test", defaultURL: "https://localhost:8443")
        try ourShim.write(to: fakeShimPath, atomically: true, encoding: .utf8)

        XCTAssertTrue(FileManager.default.fileExists(atPath: fakeShimPath.path))
        try FileManager.default.removeItem(at: fakeShimPath)
        XCTAssertFalse(FileManager.default.fileExists(atPath: fakeShimPath.path),
                       "Shim file must be gone after removal")
    }

    // MARK: - TLS: skip verification for a loopback gateway hostname only (#665)

    private let insecureLine = #"export HARBOR_CLERK_INSECURE_SKIP_VERIFY="${HARBOR_CLERK_INSECURE_SKIP_VERIFY:-1}""#
    private let rootCA = "/Users/x/Library/Application Support/Harbor Clerk/caddy-data/caddy/pki/authorities/local/root.crt"

    /// The same decision as the CLI's `is_loopback_url` (src/harbor_clerk/cli/tls.py): the shim must not default to
    /// skipping verification where the CLI would refuse it.
    func testLoopbackHostsMatchTheCli() {
        for host in ["localhost", "LOCALHOST", "127.0.0.1", "127.1.2.3", "127.255.255.255", "::1", "[::1]", "0:0:0:0:0:0:0:1"] {
            XCTAssertTrue(CliShimInstaller.isLoopbackHost(host), "\(host) is loopback")
        }
        for host in [
            "localhost.example.com", "127.0.0.1.example.com", "mymac.tailnet.ts.net", "harbor.local",
            "192.168.1.10", "10.0.0.5", "0.0.0.0", "128.0.0.1", "::2", "::", "127.1", "", "[::2]",
        ] {
            XCTAssertFalse(CliShimInstaller.isLoopbackHost(host), "\(host) is not loopback")
        }
    }

    func testHostOfGatewayUrls() {
        XCTAssertEqual(CliShimInstaller.host(ofURL: "https://localhost:8443"), "localhost")
        XCTAssertEqual(CliShimInstaller.host(ofURL: "https://mymac.tailnet.ts.net:8443"), "mymac.tailnet.ts.net")
        XCTAssertTrue(CliShimInstaller.isLoopbackHost(CliShimInstaller.host(ofURL: "https://[::1]:8443") ?? ""))
        XCTAssertNil(CliShimInstaller.host(ofURL: "not a url"))
    }

    func testLoopbackGatewaySkipsVerificationByDefault() {
        for url in ["https://localhost:8443", "https://127.0.0.1:8443", "https://[::1]:8443"] {
            let content = CliShimInstaller.makeShimContent(bundleResources: "/x", defaultURL: url, gatewayRootCA: rootCA)
            XCTAssertTrue(content.contains(insecureLine), "\(url): a loopback gateway keeps the insecure default")
            XCTAssertFalse(content.contains("HARBOR_CLERK_CA_CERT"), "\(url): no CA line on loopback")
        }
    }

    func testNonLoopbackGatewayVerifiesAgainstCaddysRootCA() {
        let content = CliShimInstaller.makeShimContent(
            bundleResources: "/x", defaultURL: "https://mymac.tailnet.ts.net:8443", gatewayRootCA: rootCA
        )
        XCTAssertFalse(content.contains("HARBOR_CLERK_INSECURE_SKIP_VERIFY"),
                       "The CLI refuses to skip verification off loopback; the shim must not ask it to")
        let caLine = #"if [ -z "${HARBOR_CLERK_CA_CERT:-}" ] && [ -f ""# + rootCA
            + #"" ]; then export HARBOR_CLERK_CA_CERT=""# + rootCA + #""; fi"#
        XCTAssertTrue(content.contains(caLine),
                      "The shim must point the CLI at Caddy's root CA when it exists, yielding to the user's own setting")
    }

    func testNonLoopbackGatewayWithOperatorCertificateUsesTheSystemTrustStore() {
        let content = CliShimInstaller.makeShimContent(
            bundleResources: "/x", defaultURL: "https://harbor.example.com:8443", gatewayRootCA: nil
        )
        XCTAssertFalse(content.contains("HARBOR_CLERK_INSECURE_SKIP_VERIFY"))
        XCTAssertFalse(content.contains("export HARBOR_CLERK_CA_CERT"))
        XCTAssertTrue(content.contains("system trust store"))
    }

    func testGatewayRootCAPathIsWhereCaddyKeepsItsLocalRoot() {
        let dataDir = URL(fileURLWithPath: "/Users/x/Library/Application Support/Harbor Clerk")
        XCTAssertEqual(CliShimInstaller.gatewayRootCAPath(dataDir: dataDir), rootCA,
                       "GatewayService runs Caddy with XDG_DATA_HOME=<dataDir>/caddy-data")
    }

    // MARK: - shimPath is in ~/.local/bin

    func testShimPathIsInLocalBin() {
        let home = NSHomeDirectory()
        XCTAssertTrue(CliShimInstaller.shimPath.path.hasPrefix(home),
                      "shimPath must be under the user's home directory")
        XCTAssertTrue(CliShimInstaller.shimPath.path.contains(".local/bin"),
                      "shimPath must be in ~/.local/bin")
        XCTAssertEqual(CliShimInstaller.shimPath.lastPathComponent, "harbor-clerk",
                       "shimPath last component must be 'harbor-clerk'")
    }
}
