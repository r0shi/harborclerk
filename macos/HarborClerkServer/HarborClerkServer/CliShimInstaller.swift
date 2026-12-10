import Foundation

/// Status of the `harbor-clerk` shim at `~/.local/bin/harbor-clerk`.
enum CliShimStatus: Equatable {
    /// No shim file exists (or it exists but isn't ours).
    case notInstalled
    /// Our shim is present and its embedded bundle path + API URL match current settings.
    case installed(path: String)
    /// Our shim is present but the embedded bundle path or API URL is stale
    /// (app moved, reinstalled, or apiPort changed in Preferences).
    case installedOutdated(path: String, currentBundle: String)
}

/// Installs and manages the `harbor-clerk` CLI shim at `~/.local/bin/harbor-clerk`.
///
/// The shim is a small shell script that delegates to the bundled Python venv.
/// `BUNDLE_RESOURCES` and `HARBOR_CLERK_URL` are baked in at install time from
/// `Bundle.main.resourceURL` and `AppSettings.shared.localMCPBaseURL` respectively.
/// If the user moves the app or changes the gateway port they must re-install via
/// Preferences to refresh the shim — `currentStatus()` reports `installedOutdated`
/// in either case so the UI button surfaces "Re-install".
///
/// The `HARBOR_CLERK_URL` line uses `${VAR:-default}` so the user can still
/// override it in their shell for unusual deployments (e.g. pointing the CLI
/// at a different Harbor Clerk instance on the network).
///
/// No privileged code is required — `~/.local/bin` is under the user's home directory.
final class CliShimInstaller {

    // MARK: - Public API

    /// Canonical install path.
    static let shimPath: URL = URL(fileURLWithPath: NSHomeDirectory())
        .appendingPathComponent(".local/bin/harbor-clerk")

    /// Read the shim (if any) and determine its relationship to the current bundle.
    static func currentStatus() -> CliShimStatus {
        let url = shimPath
        guard FileManager.default.fileExists(atPath: url.path) else {
            return .notInstalled
        }

        // Read the file; if unreadable treat as not-ours
        guard let contents = try? String(contentsOf: url, encoding: .utf8) else {
            return .notInstalled
        }

        // The shim must contain our marker line to be ours
        guard contents.contains("# harbor-clerk — installed by Harbor Clerk Server") else {
            // Some other harbor-clerk script lives here — leave it alone
            return .notInstalled
        }

        // Extract the embedded BUNDLE_RESOURCES path
        guard let bundleLine = contents.components(separatedBy: "\n").first(where: { $0.hasPrefix("BUNDLE_RESOURCES=") }) else {
            return .notInstalled
        }
        // Strip 'BUNDLE_RESOURCES=' prefix and any surrounding quotes
        let embeddedBundle = bundleLine
            .dropFirst("BUNDLE_RESOURCES=".count)
            .trimmingCharacters(in: CharacterSet(charactersIn: "\""))

        let currentBundle = Bundle.main.resourceURL!.path
        let currentDefaultURL = AppSettings.shared.localMCPBaseURL

        // Detect "stale URL": the shim's baked-in URL no longer matches the
        // configured local HTTPS gateway. Older shims had no URL line at all
        // or used the direct HTTP API port — treat them as outdated so the
        // user gets prompted to re-install.
        let embeddedDefaultURL = extractEmbeddedDefaultURL(from: contents)

        // A shim whose script differs from what install() writes today is outdated too: one written before
        // the CLI refused to skip TLS verification off loopback (#665) still skips it for a LAN or Tailscale
        // gateway hostname, and the CLI now refuses that until the shim is re-installed.
        let expected = makeShimContent(
            bundleResources: currentBundle,
            defaultURL: currentDefaultURL,
            gatewayRootCA: currentGatewayRootCA()
        )
        if embeddedBundle == currentBundle && embeddedDefaultURL == currentDefaultURL && contents == expected {
            return .installed(path: url.path)
        } else {
            return .installedOutdated(path: url.path, currentBundle: currentBundle)
        }
    }

    /// Parse the default URL from the `export HARBOR_CLERK_URL=...` line in a shim.
    /// Returns nil if the URL line is absent or unparseable — `currentStatus`
    /// then treats the shim as outdated.
    static func extractEmbeddedDefaultURL(from shimContents: String) -> String? {
        guard let urlLine = shimContents.components(separatedBy: "\n").first(where: { $0.hasPrefix("export HARBOR_CLERK_URL=") }) else {
            return nil
        }
        // The line shape is: export HARBOR_CLERK_URL="${HARBOR_CLERK_URL:-https://localhost:PORT}"
        // Find the default-value substring after ":-" and return it whole.
        guard let defaultMarker = urlLine.range(of: ":-"),
              let closeBrace = urlLine.range(of: "}", range: defaultMarker.upperBound..<urlLine.endIndex) else {
            return nil
        }
        return String(urlLine[defaultMarker.upperBound..<closeBrace.lowerBound])
    }

    /// Write the shim to `~/.local/bin/harbor-clerk`, creating the directory if needed.
    /// Sets executable permissions (0o755) after writing.
    static func install() throws {
        let bundle = Bundle.main.resourceURL!.path
        let defaultURL = AppSettings.shared.localMCPBaseURL
        let shim = makeShimContent(bundleResources: bundle, defaultURL: defaultURL, gatewayRootCA: currentGatewayRootCA())

        let dir = shimPath.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true, attributes: nil)

        try shim.write(to: shimPath, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: shimPath.path)
    }

    /// Remove the shim if it was installed by Harbor Clerk Server. No-ops on anything else.
    static func uninstall() throws {
        let status = currentStatus()
        switch status {
        case .installed, .installedOutdated:
            try FileManager.default.removeItem(at: shimPath)
        case .notInstalled:
            // Nothing to do — either absent or not ours
            break
        }
    }

    // MARK: - Internal helpers

    /// Where Caddy keeps the root CA it signs the gateway's certificate with under `tls internal`:
    /// GatewayService runs it with `XDG_DATA_HOME` = `<dataDir>/caddy-data`.
    static func gatewayRootCAPath(dataDir: URL) -> String {
        dataDir.appendingPathComponent("caddy-data/caddy/pki/authorities/local/root.crt").path
    }

    /// The root CA to verify the gateway against, or nil when the operator supplied the certificate
    /// (custom mode: it chains to whatever CA they chose, which the system trust store may already hold).
    static func currentGatewayRootCA() -> String? {
        AppSettings.shared.gatewayCertificateMode == .internal ? gatewayRootCAPath(dataDir: AppSettings.dataDir) : nil
    }

    /// Whether `host` is loopback the way the CLI's `is_loopback_url` decides it
    /// (`src/harbor_clerk/cli/tls.py`): `localhost`, an IPv4 address in 127.0.0.0/8, or the IPv6 loopback.
    /// Brackets around an IPv6 literal are ignored; a name that merely starts like loopback is not loopback.
    static func isLoopbackHost(_ host: String) -> Bool {
        var value = host.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if value.hasPrefix("[") && value.hasSuffix("]") {
            value = String(value.dropFirst().dropLast())
        }
        if value == "localhost" {
            return true
        }
        var v4 = in_addr()
        if inet_pton(AF_INET, value, &v4) == 1 {
            return UInt32(bigEndian: v4.s_addr) >> 24 == 127
        }
        var v6 = in6_addr()
        if inet_pton(AF_INET6, value, &v6) == 1 {
            let bytes = withUnsafeBytes(of: &v6) { Array($0) }
            return bytes.dropLast().allSatisfy { $0 == 0 } && bytes.last == 1
        }
        return false
    }

    /// The host of a gateway URL such as `https://[::1]:8443`, or nil if it has none.
    static func host(ofURL url: String) -> String? {
        guard let host = URLComponents(string: url)?.host, !host.isEmpty else { return nil }
        return host
    }

    /// The shim's TLS lines for the gateway at `defaultURL` (#665). The CLI skips verification for a loopback
    /// host only, so the shim defaults to skipping it only there. For any other hostname it verifies: against
    /// Caddy's local root CA when the gateway signs its own certificate and that file exists, else against the
    /// system trust store (an operator-supplied certificate). Every line yields to the user's own environment.
    static func tlsLines(defaultURL: String, gatewayRootCA: String?) -> String {
        if let host = host(ofURL: defaultURL), isLoopbackHost(host) {
            return #"export HARBOR_CLERK_INSECURE_SKIP_VERIFY="${HARBOR_CLERK_INSECURE_SKIP_VERIFY:-1}""#
        }
        guard let rootCA = gatewayRootCA else {
            return "# The gateway's hostname is not loopback: TLS is verified against the system trust store."
        }
        return "# The gateway's hostname is not loopback: TLS is verified against Caddy's local root CA.\n"
            + #"if [ -z "${HARBOR_CLERK_CA_CERT:-}" ] && [ -f ""# + rootCA
            + #"" ]; then export HARBOR_CLERK_CA_CERT=""# + rootCA + #""; fi"#
    }

    /// Generate the shim script content with `BUNDLE_RESOURCES` and the
    /// default local HTTPS gateway URL baked in. The URL line uses `${VAR:-default}` so a
    /// user can still override `HARBOR_CLERK_URL` in their shell for unusual
    /// deployments (e.g. pointing the CLI at a different Harbor Clerk
    /// instance on the network).
    static func makeShimContent(bundleResources: String, defaultURL: String, gatewayRootCA: String? = nil) -> String {
        return """
        #!/bin/sh
        # harbor-clerk — installed by Harbor Clerk Server
        # Invokes the bundled Python via Harbor Clerk Server.app's venv.
        # Re-install via Preferences if you move/reinstall the app or change the HTTPS gateway port.
        BUNDLE_RESOURCES="\(bundleResources)"
        export PATH="$BUNDLE_RESOURCES/venv/bin:/usr/bin:/bin"
        export PYTHONPATH="$BUNDLE_RESOURCES/venv/lib"
        export PYTHONDONTWRITEBYTECODE=1
        export HARBOR_CLERK_URL="${HARBOR_CLERK_URL:-\(defaultURL)}"
        \(tlsLines(defaultURL: defaultURL, gatewayRootCA: gatewayRootCA))
        exec "$BUNDLE_RESOURCES/venv/bin/python" -m harbor_clerk.cli.main "$@"
        """
    }
}
