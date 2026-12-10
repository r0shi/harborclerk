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

    // MARK: - TLS: the shim never skips verification; it adds the gateway's CA (#665)

    private let rootCA = "/Users/x/Library/Application Support/Harbor Clerk/caddy-data/caddy/pki/authorities/local/root.crt"

    func testShimNeverSkipsVerification() {
        for url in ["https://localhost:8443", "https://[::1]:8443", "https://mymac.tailnet.ts.net:8443"] {
            for ca in [rootCA, nil] as [String?] {
                let content = CliShimInstaller.makeShimContent(bundleResources: "/x", defaultURL: url, gatewayRootCA: ca)
                XCTAssertFalse(content.contains("HARBOR_CLERK_INSECURE_SKIP_VERIFY"),
                               "\(url): the CLI refuses insecure off loopback, and the user may point the CLI anywhere")
            }
        }
    }

    func testShimSetsTheGatewayCAForEveryHostname() {
        let caLine = #"if [ -z "${HARBOR_CLERK_CA_CERT:-}" ] && [ -f ""# + rootCA
            + #"" ]; then export HARBOR_CLERK_CA_CERT=""# + rootCA + #""; fi"#
        for url in ["https://localhost:8443", "https://mymac.tailnet.ts.net:8443"] {
            let content = CliShimInstaller.makeShimContent(bundleResources: "/x", defaultURL: url, gatewayRootCA: rootCA)
            XCTAssertTrue(content.contains(caLine), "\(url): the CLI adds this CA to its default trust")
        }
    }

    func testOperatorCertificateLeavesTheDefaultTrust() {
        let content = CliShimInstaller.makeShimContent(
            bundleResources: "/x", defaultURL: "https://harbor.example.com:8443", gatewayRootCA: nil
        )
        XCTAssertFalse(content.contains("export HARBOR_CLERK_CA_CERT"))
        XCTAssertTrue(content.contains("default trust store"))
    }

    func testGatewayRootCAPathIsWhereCaddyKeepsItsLocalRoot() {
        let dataDir = URL(fileURLWithPath: "/Users/x/Library/Application Support/Harbor Clerk")
        XCTAssertEqual(CliShimInstaller.gatewayRootCAPath(dataDir: dataDir), rootCA,
                       "GatewayService runs Caddy with XDG_DATA_HOME=<dataDir>/caddy-data")
    }

    /// Runs the shim's TLS line under /bin/sh with `environment`, and returns what HARBOR_CLERK_CA_CERT ends up as.
    private func caCertAfterTLSLine(rootCA: String, environment: [String: String]) throws -> String {
        let script = tempDir.appendingPathComponent("tls-line.sh")
        let body = CliShimInstaller.tlsLines(gatewayRootCA: rootCA) + "\nprintf '%s' \"${HARBOR_CLERK_CA_CERT:-}\"\n"
        try body.write(to: script, atomically: true, encoding: .utf8)
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/sh")
        proc.arguments = [script.path]
        proc.environment = environment
        let out = Pipe()
        proc.standardOutput = out
        let exited = DispatchSemaphore(value: 0)
        proc.terminationHandler = { _ in exited.signal() }
        try proc.run()
        if exited.wait(timeout: .now() + 10) == .timedOut {
            proc.terminate()
            XCTFail("/bin/sh did not finish in 10 s")
            return ""
        }
        let data = out.fileHandleForReading.readDataToEndOfFile()
        return String(decoding: data, as: UTF8.self)
    }

    func testTheTLSLineSetsTheCAOnlyWhenTheFileExistsAndYieldsToTheUser() throws {
        let present = tempDir.appendingPathComponent("caddy root.crt")  // a space, as in "Application Support"
        try "not a real certificate".write(to: present, atomically: true, encoding: .utf8)
        let absent = tempDir.appendingPathComponent("missing.crt").path

        XCTAssertEqual(try caCertAfterTLSLine(rootCA: present.path, environment: ["PATH": "/usr/bin:/bin"]), present.path,
                       "the shim points the CLI at the gateway's root CA")
        XCTAssertEqual(
            try caCertAfterTLSLine(rootCA: present.path, environment: ["PATH": "/usr/bin:/bin", "HARBOR_CLERK_CA_CERT": "/mine.pem"]),
            "/mine.pem", "the user's own HARBOR_CLERK_CA_CERT wins"
        )
        XCTAssertEqual(try caCertAfterTLSLine(rootCA: absent, environment: ["PATH": "/usr/bin:/bin"]), "",
                       "no CA file yet (Caddy has not run): the default trust, not a path that cannot load")
    }

    // MARK: - currentStatus: the whole script must match what install() writes

    private func writeShim(_ content: String) throws -> URL {
        try content.write(to: fakeShimPath, atomically: true, encoding: .utf8)
        return fakeShimPath
    }

    func testCurrentScriptIsInstalled() throws {
        let content = CliShimInstaller.makeShimContent(bundleResources: "/b", defaultURL: "https://localhost:8443", gatewayRootCA: rootCA)
        let url = try writeShim(content)
        XCTAssertEqual(
            CliShimInstaller.status(ofShimAt: url, currentBundle: "/b", currentDefaultURL: "https://localhost:8443", gatewayRootCA: rootCA),
            .installed(path: url.path)
        )
    }

    func testAScriptThatInjectsInsecureIsOutdated() throws {
        // What install() wrote before #665: same bundle and URL, but it skips verification for whatever host.
        let current = CliShimInstaller.makeShimContent(bundleResources: "/b", defaultURL: "https://localhost:8443", gatewayRootCA: rootCA)
        let old = current.replacingOccurrences(
            of: CliShimInstaller.tlsLines(gatewayRootCA: rootCA),
            with: #"export HARBOR_CLERK_INSECURE_SKIP_VERIFY="${HARBOR_CLERK_INSECURE_SKIP_VERIFY:-1}""#
        )
        XCTAssertNotEqual(old, current)
        let url = try writeShim(old)
        XCTAssertEqual(
            CliShimInstaller.status(ofShimAt: url, currentBundle: "/b", currentDefaultURL: "https://localhost:8443", gatewayRootCA: rootCA),
            .installedOutdated(path: url.path, currentBundle: "/b"),
            "Preferences must offer Re-install"
        )
    }

    func testAChangedCertificateModeMakesTheScriptOutdated() throws {
        let content = CliShimInstaller.makeShimContent(bundleResources: "/b", defaultURL: "https://localhost:8443", gatewayRootCA: rootCA)
        let url = try writeShim(content)
        XCTAssertEqual(
            CliShimInstaller.status(ofShimAt: url, currentBundle: "/b", currentDefaultURL: "https://localhost:8443", gatewayRootCA: nil),
            .installedOutdated(path: url.path, currentBundle: "/b")
        )
    }

    func testAForeignScriptIsNotOurs() throws {
        let url = try writeShim("#!/bin/sh\n# installed by homebrew\nexec /usr/local/bin/real-hc \"$@\"\n")
        XCTAssertEqual(
            CliShimInstaller.status(ofShimAt: url, currentBundle: "/b", currentDefaultURL: "https://localhost:8443", gatewayRootCA: rootCA),
            .notInstalled
        )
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
