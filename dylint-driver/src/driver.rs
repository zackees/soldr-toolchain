//! Dylint's driver, plus Clippy in the same compile when asked.
//!
//! Derived from `dylint_driver` 6.8.0 (Trail of Bits, MIT OR Apache-2.0) with
//! the code for other compilers removed: this crate builds on one nightly.
//!
//! Clippy is linked here and not loaded as a lint library because two things
//! only a driver can do: Clippy finds its symbols by position in a table fixed
//! at startup, and `clippy-driver` turns off two MIR checks and format-argument
//! flattening before the compiler session exists.

use anyhow::{bail, ensure, Result};
use dylint_internal::{env, parse_path_with_toolchain, rustup::is_rustc};
use std::{
    collections::BTreeSet,
    ffi::CString,
    path::{Path, PathBuf},
};

use crate::untracked_state::{hash_from_env, UNTRACKED_STATE_VARS};

/// The library ABI version, not Dylint's release version.
const DYLINT_VERSION: &str = "0.1.0";

/// `1` runs every Clippy lint next to the lint libraries. Named `DYLINT_*`
/// because zccache hashes those variables into its keys.
pub(crate) const CLIPPY_VAR: &str = "DYLINT_SOLDR_CLIPPY";

/// Target kinds the lint libraries apply to, such as `lib,bins`. Unset means
/// every kind. Clippy always checks whatever Cargo compiles.
pub(crate) const LIBRARY_TARGETS_VAR: &str = "DYLINT_SOLDR_LIBRARY_TARGETS";

type DylintVersionFunc = unsafe fn() -> *mut std::os::raw::c_char;
type RegisterLintsFunc =
    unsafe fn(sess: &rustc_session::Session, store: &mut rustc_lint::LintStore);

#[derive(Clone, Eq, Ord, PartialEq, PartialOrd)]
struct Lint {
    name: &'static str,
    level: rustc_lint::Level,
    desc: &'static str,
}

fn known_lints(store: &rustc_lint::LintStore) -> BTreeSet<Lint> {
    store
        .get_lints()
        .iter()
        .map(|lint| Lint {
            name: lint.name,
            level: lint.default_level,
            desc: lint.desc,
        })
        .collect()
}

struct Callbacks {
    libraries: Vec<LoadedLibrary>,
    clippy: bool,
}

impl rustc_driver::Callbacks for Callbacks {
    fn config(&mut self, config: &mut rustc_interface::Config) {
        let previous = config.register_lints.take();
        let libraries = std::mem::take(&mut self.libraries);
        let clippy = self.clippy;
        config.register_lints = Some(Box::new(move |sess, store| {
            if let Some(previous) = &previous {
                previous(sess, store);
            }
            track_environment(sess);
            if is_skipped_dependency() {
                return;
            }
            let listing = env::var(env::DYLINT_LIST).is_ok_and(|value| value != "0");
            let before = listing.then(|| known_lints(store));
            if clippy {
                register_clippy(sess, store);
            }
            for library in &libraries {
                track_file(sess, &library.path);
                if let Err(error) = library.register_lints(sess, store) {
                    sess.dcx().err(error.to_string());
                }
            }
            if let Some(before) = before {
                print_lints(&known_lints(store), &before);
                std::process::exit(0);
            }
        }));

        // Lint libraries built on `clippy_utils` share this table, so it is
        // set whether or not Clippy's own lints run.
        config.extra_symbols = clippy_utils::sym::EXTRA_SYMBOLS.into();
        config.opts.unstable_opts.mir_opt_level = Some(0);
        if clippy {
            // The rest of `clippy-driver`'s `ClippyCallbacks::config`.
            config.opts.unstable_opts.mir_enable_passes = vec![
                ("CheckNull".to_owned(), false),
                ("CheckAlignment".to_owned(), false),
            ];
            config.opts.unstable_opts.flatten_format_args = false;
        }
    }
}

fn is_skipped_dependency() -> bool {
    env::var(env::DYLINT_NO_DEPS).is_ok_and(|value| value != "0")
        && env::var(env::CARGO_PRIMARY_PACKAGE).is_err()
}

/// Tell Cargo to run the compiler again when one of these changes.
fn track_environment(sess: &rustc_session::Session) {
    for var in UNTRACKED_STATE_VARS {
        let value = std::env::var(var).ok();
        sess.env_depinfo.lock().insert((
            rustc_span::Symbol::intern(var),
            value.as_deref().map(rustc_span::Symbol::intern),
        ));
    }
}

fn track_file(sess: &rustc_session::Session, path: &Path) {
    if let Some(path) = path.to_str() {
        sess.file_depinfo
            .lock()
            .insert(rustc_span::Symbol::intern(path));
    }
}

fn register_clippy(sess: &rustc_session::Session, store: &mut rustc_lint::LintStore) {
    // `clippy::cargo` and the `msrv` check read the manifest.
    if Path::new("Cargo.toml").exists() {
        track_file(sess, Path::new("Cargo.toml"));
    }
    let mut lints = declare_clippy_lint::LintListBuilder::default();
    lints.insert(clippy_lints::declared_lints::LINTS);
    lints.register(store);
    clippy_lints::register_lint_passes(store, clippy_config::Conf::load(sess));
}

/// `CLIPPY_ARGS` as `cargo clippy` encodes it, plus its `--cfg clippy`.
fn clippy_args(encoded: &str) -> Vec<String> {
    encoded
        .split("__CLIPPY_HACKERY__")
        .filter(|arg| !arg.is_empty() && *arg != "--no-deps")
        .map(str::to_owned)
        .chain(["--cfg".to_owned(), "clippy".to_owned()])
        .collect()
}

/// Whether the lint libraries apply to the crate this command line compiles.
///
/// Excluded crates do not load them at all. Loading one sets
/// `cfg(dylint_lib)`, and source gated on it would then name unknown lints.
fn libraries_apply(args: &[String], only: &str, is_example: bool) -> bool {
    if only.is_empty() {
        return true;
    }
    let wants = |kind: &str| only.split(',').any(|wanted| wanted.trim() == kind);
    let value_of = |flag: &str| {
        args.iter()
            .position(|arg| arg == flag)
            .and_then(|index| args.get(index + 1))
            .map(String::as_str)
    };
    let is_build_script =
        value_of("--crate-name").is_some_and(|name| name.starts_with("build_script_"));
    if is_build_script {
        // Cargo builds these for every selection, so they were always linted.
        return true;
    }
    if args.iter().any(|arg| arg == "--test") {
        // Cargo does not say whether a harness is a test or a benchmark.
        return wants("tests") || wants("benches");
    }
    match value_of("--crate-type") {
        Some("bin") if is_example => wants("examples"),
        Some("bin") => wants("bins"),
        Some(_) => wants("lib"),
        // `harness = false`: Cargo passes neither `--test` nor a crate type.
        None => wants("tests") || wants("benches"),
    }
}

/// Whether the compiled source lives in its package's `examples` directory.
///
/// Cargo tells the compiler nothing else: it sets `CARGO_BIN_NAME` for
/// examples too. An example kept elsewhere counts as a binary, so it is
/// linted rather than skipped.
fn is_example(args: &[String], working_dir: &Path, package: &Path) -> bool {
    args.iter()
        .find(|arg| arg.ends_with(".rs") && !arg.starts_with('-'))
        .map(|source| working_dir.join(source))
        .and_then(|source| {
            let inside = source.strip_prefix(package).ok()?;
            inside.components().next().map(|first| first.as_os_str() == "examples")
        })
        .unwrap_or(false)
}

struct LoadedLibrary {
    path: PathBuf,
    library: libloading::Library,
}

impl LoadedLibrary {
    /// Load every library before the session starts, and never unload one: a
    /// lint library's thread-locals outlive it (nagisa/rust_libloading#5).
    fn open(path: PathBuf) -> Self {
        #[cfg(unix)]
        let library = unsafe {
            use libloading::os::unix::{Library, RTLD_LAZY, RTLD_LOCAL};
            Library::open(Some(&path), RTLD_LAZY | RTLD_LOCAL | libc::RTLD_NODELETE).map(Into::into)
        };
        #[cfg(not(unix))]
        let library = unsafe { libloading::Library::new(&path) };
        match library {
            Ok(library) => Self { path, library },
            Err(error) => rustc_session::EarlyDiagCtxt::new(Default::default()).early_fatal(
                format!("could not load library `{}`: {error}", path.display()),
            ),
        }
    }

    fn register_lints(
        &self,
        sess: &rustc_session::Session,
        store: &mut rustc_lint::LintStore,
    ) -> Result<()> {
        let path = self.path.display();
        let Ok(version) = (unsafe { self.library.get::<DylintVersionFunc>(b"dylint_version") })
        else {
            bail!("could not find `dylint_version` in `{path}`");
        };
        let version = unsafe { CString::from_raw(version()) }.into_string()?;
        ensure!(
            version == DYLINT_VERSION,
            "`{path}` has dylint version `{version}`, but `{DYLINT_VERSION}` was expected"
        );
        let Ok(register) = (unsafe { self.library.get::<RegisterLintsFunc>(b"register_lints") })
        else {
            bail!("could not find `register_lints` in `{path}`");
        };
        unsafe { register(sess, store) };
        Ok(())
    }
}

fn print_lints(after: &BTreeSet<Lint>, before: &BTreeSet<Lint>) {
    let added: Vec<&Lint> = after.difference(before).collect();
    let name_width = added.iter().map(|lint| lint.name.len()).max().unwrap_or(0);
    let level_width = added
        .iter()
        .map(|lint| lint.level.as_str().len())
        .max()
        .unwrap_or(0);
    for Lint { name, level, desc } in added {
        println!(
            "    {:<name_width$}    {:<level_width$}    {desc}",
            name.to_lowercase(),
            level.as_str()
        );
    }
}

/// Run the compiler over Cargo's wrapper arguments.
pub(crate) fn run(args: &[String]) -> Result<()> {
    if args.len() <= 1 || args.iter().any(|arg| arg == "-V") {
        println!("{} {}", env!("RUSTUP_TOOLCHAIN"), env!("CARGO_PKG_VERSION"));
        return Ok(());
    }
    let args = &args[1..];
    let clippy = std::env::var(CLIPPY_VAR).is_ok_and(|value| value == "1");
    let only = std::env::var(LIBRARY_TARGETS_VAR).unwrap_or_default();
    let example = match (std::env::current_dir(), std::env::var_os("CARGO_MANIFEST_DIR")) {
        (Ok(working_dir), Some(package)) => is_example(args, &working_dir, Path::new(&package)),
        _ => false,
    };
    let paths = if libraries_apply(args, &only, example) {
        library_paths()
    } else {
        Vec::new()
    };
    let rustc_args = rustc_args(args, &paths, clippy)?;
    log::debug!("{rustc_args:?}");
    let mut callbacks = Callbacks {
        libraries: paths.into_iter().map(LoadedLibrary::open).collect(),
        clippy,
    };
    rustc_driver::compiler_entrypoint(&rustc_args, &mut callbacks);
    Ok(())
}

fn library_paths() -> Vec<PathBuf> {
    env::var(env::DYLINT_LIBS)
        .ok()
        .and_then(|encoded| serde_json::from_str(&encoded).ok())
        .unwrap_or_default()
}

fn rustc_args(args: &[String], paths: &[PathBuf], clippy: bool) -> Result<Vec<String>> {
    let (rustc, args) = match args.split_first() {
        Some((first, rest)) if is_rustc(first) => (first.clone(), rest),
        _ => ("rustc".to_owned(), args),
    };
    let mut rustc_args = vec![rustc];
    if let (Ok(home), Ok(toolchain)) = (
        env::var(env::RUSTUP_HOME),
        env::var(env::RUSTUP_TOOLCHAIN),
    ) {
        let sysroot = Path::new(&home).join("toolchains").join(toolchain);
        rustc_args.extend(["--sysroot".to_owned(), sysroot.display().to_string()]);
    }
    for path in paths {
        let Some((name, _)) = parse_path_with_toolchain(path) else {
            bail!("could not parse `{}`", path.display());
        };
        rustc_args.push(format!(r#"--cfg=dylint_lib="{name}""#));
    }
    if let Some(state) = hash_from_env(paths)? {
        rustc_args.push(format!("-Cmetadata=dylint-untracked-state-{state}"));
    }
    rustc_args.extend_from_slice(args);
    if let Ok(flags) = env::var(env::DYLINT_RUSTFLAGS) {
        rustc_args.extend(flags.split_whitespace().map(str::to_owned));
    }
    if clippy {
        rustc_args.extend(clippy_args(
            &std::env::var("CLIPPY_ARGS").unwrap_or_default(),
        ));
    }
    Ok(rustc_args)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn owned(args: &[&str]) -> Vec<String> {
        args.iter().map(|arg| (*arg).to_owned()).collect()
    }

    fn applies(args: &[&str], only: &str, is_example: bool) -> bool {
        libraries_apply(&owned(args), only, is_example)
    }

    #[test]
    fn libraries_follow_the_requested_target_kinds() {
        let lib = ["--crate-name", "a", "--crate-type", "lib"];
        let bin = ["--crate-name", "a", "--crate-type", "bin"];
        let harness = ["--crate-name", "a", "--test"];
        let script = ["--crate-name", "build_script_build", "--crate-type", "bin"];
        let no_harness = ["--crate-name", "a", "--cfg", "test"];
        assert!(applies(&lib, "lib,bins", false));
        assert!(applies(&bin, "lib,bins", false));
        assert!(applies(&script, "lib,bins", false));
        assert!(!applies(&bin, "lib,bins", true), "an example");
        assert!(applies(&bin, "examples", true));
        assert!(!applies(&harness, "lib,bins", false), "a binary's unit tests");
        assert!(!applies(&no_harness, "lib,bins", false), "a custom harness");
        assert!(applies(&no_harness, "benches", false));
        assert!(applies(&harness, "lib,tests", false));
        assert!(!applies(&bin, "lib", false));
    }

    #[test]
    fn only_the_packages_own_examples_directory_holds_examples() {
        let root = Path::new("work");
        let package = root.join("app");
        let example = |source: &str| {
            is_example(&owned(&["--crate-name", "a", source, "--crate-type", "bin"]), root, &package)
        };
        assert!(example("app/examples/demo.rs"));
        assert!(example("app/examples/demo/main.rs"));
        assert!(!example("app/src/bin/examples.rs"));
        assert!(!example("app/src/examples/tool.rs"));
        assert!(!example("other/examples/demo.rs"));
    }

    #[test]
    fn no_selection_applies_everywhere() {
        assert!(applies(&["--crate-name", "a", "--test"], "", false));
    }

    #[test]
    fn clippy_args_use_cargo_clippys_encoding() {
        assert_eq!(
            clippy_args("-D__CLIPPY_HACKERY__warnings__CLIPPY_HACKERY__--no-deps__CLIPPY_HACKERY__"),
            ["-D", "warnings", "--cfg", "clippy"]
        );
        assert_eq!(clippy_args(""), ["--cfg", "clippy"]);
    }
}
