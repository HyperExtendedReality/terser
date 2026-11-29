#![cfg_attr(all(windows, not(test)), windows_subsystem = "windows")]

fn main() {
    terser_fast::run_entry();
}
