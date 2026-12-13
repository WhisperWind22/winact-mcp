//! Portable entry point for the optional Windows capture sidecar.

use serde_json::{json, Value};

#[cfg(any(windows, test))]
mod framing;
#[cfg(windows)]
mod windows_runtime;

fn probe_document() -> Value {
    json!({
        "name": "winact-native",
        "version": env!("CARGO_PKG_VERSION"),
        "available": cfg!(windows),
        "state": if cfg!(windows) { "available" } else { "unsupported_platform" },
        "capabilities": if cfg!(windows) {
            vec!["stdio-json", "wgc", "dxgi", "desktop", "window"]
        } else {
            Vec::<&str>::new()
        }
    })
}

fn main() {
    let arguments: Vec<String> = std::env::args().skip(1).collect();
    if arguments.as_slice() == ["--probe"] {
        println!("{}", probe_document());
        return;
    }
    if !arguments.is_empty() {
        eprintln!("winact-native: unknown argument; supported: --probe");
        std::process::exit(2);
    }

    #[cfg(windows)]
    windows_runtime::run();

    #[cfg(not(windows))]
    {
        eprintln!("winact-native: Windows capture runtime is unsupported on this platform");
        std::process::exit(2);
    }
}

#[cfg(test)]
mod tests {
    use super::probe_document;

    #[test]
    fn probe_has_stable_public_shape() {
        let probe = probe_document();
        assert_eq!(probe["name"], "winact-native");
        assert!(probe["available"].is_boolean());
        assert!(probe["capabilities"].is_array());
    }

    #[cfg(not(windows))]
    #[test]
    fn non_windows_probe_is_explicitly_unsupported() {
        let probe = probe_document();
        assert_eq!(probe["state"], "unsupported_platform");
        assert_eq!(probe["available"], false);
    }
}
