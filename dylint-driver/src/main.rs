#![feature(rustc_private)]
// `clippy-driver` takes the same exception: it sets compiler options directly.
#![allow(rustc::bad_opt_access)]

extern crate rustc_driver;
extern crate rustc_interface;
extern crate rustc_lint;
extern crate rustc_session;
extern crate rustc_span;

mod driver;
mod untracked_state;

// `rustc` and `clippy-driver` both do this; without it the compiler runs on
// the system allocator.
rustc_driver::override_c_allocator_in_binary!();

fn main() -> anyhow::Result<()> {
    env_logger::init();
    let args: Vec<String> = std::env::args_os()
        .map(|arg| arg.to_string_lossy().into_owned())
        .collect();
    driver::run(&args)
}
