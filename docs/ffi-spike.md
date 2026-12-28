# FFI spike — tm on Linux x86-64 (Blood 0.0.23)

Host validated: Linux x86-64, glibc, Clang 23.1.7. No C shim was needed; all
primitives are pure Blood `extern service Sys` declarations in `src/sys.blood`.

## Primitive table

| Primitive | Result | Notes |
|---|---|---|
| `fork`, `wait4` (with `struct rusage *`) | pure | `mut status: i32` and `mut ru: Rusage` cross as C pointers. |
| `execvp` | pure | `file: std.ffi.CStr`, `@ptr argv: [u64]` built before fork from CStr pointers in a `Vec<u64>`. |
| `pipe2` + `O_CLOEXEC` | pure | `mut fds: PipePair { read: i32, write: i32 }` crosses as pointer. |
| `signalfd`, `sigprocmask`, `sigtimedwait` | pure | `SigSet { words: [u64; 16] }` (128 bytes); `SIG_BLOCK=0`, `SIG_UNBLOCK=1`, `SIG_SETMASK=2`. |
| `poll` | pure | `mut fds: PollFd { fd: i32, events: i16, revents: i16 }`, `nfds: u64`, timeout `i32`. |
| `read`, `write`, `close`, `_exit` | pure | `@ptr mut buf: [u8]` crosses as `u8 *`; counts are `u64`/`i64`. |
| `kill`, `signal`, `getpid`, `sysconf`, `readlink`, `uname` | pure | `readlink` path uses `std.ffi.CStr`; `signal(sig, 0)` resets child SIGINT/SIGTERM/SIGCHLD/SIGPIPE to `SIG_DFL`; `uname` fills the 390-byte Linux `utsname` for the x86-64 guard. |
| `syscall` (`SYS_perf_event_open=298`) | pure | Declared fixed 6-argument `(nr, @ptr mut attr, a2..a5)`; glibc x86-64 `syscall` moves integer args in registers and does not inspect `%al`. |
| `execvp` argv construction | pure | `std.ffi.CStr.from_str` in a `std.mem.Arena` plus a `Vec<u64>` of `CStr.as_ptr()` values and trailing `0`. |

## ABI values checked against host headers

- `std.mem.size_of<Rusage>() == 144`: `Timeval` (2 x `i64`) x2 + 14 `i64` fields.
- `perf_event_attr`: kernel struct is 176 bytes here; we pass `size = 128` (oldest supported prefix). Fields: `type@0 = 0` (`PERF_TYPE_HARDWARE`, u32), `size@4 = 128` (u32), `config@8 = 1` (`PERF_COUNT_HW_INSTRUCTIONS`, u64), flags word `@40` (u64):
  - `inherit` bit 1 = `0x2`
  - `enable_on_exec` bit 12 = `0x1000`
  - `disabled` bit 0 = `0x1` (required for `enable_on_exec` to start counting at exec)
  - base flags = `disabled | inherit | enable_on_exec = 4099`
  - `exclude_kernel` bit 5 = `0x20`, `exclude_hv` bit 6 = `0x40`; user-only = `4099 | 0x60 = 4195`
  - `exclude_user` bit 4 = `0x10`; kernel-only = `4099 | 0x50 = 4179`
- `perf_event_open` syscall number = 298; flags = `PERF_FLAG_FD_CLOEXEC = 8`.
- Signal numbers: `SIGINT=2`, `SIGPIPE=13`, `SIGTERM=15`, `SIGCHLD=17`; mask bits `1<<(sig-1)`.
- `SFD_CLOEXEC = O_CLOEXEC = 524288`, `SFD_NONBLOCK = O_NONBLOCK = 2048`, `WNOHANG=1`, `POLLIN=1`, `_SC_PAGESIZE=30` (4096 bytes on this host).
- `signalfd_siginfo` is 128 bytes; `ssi_signo` is little-endian `u32` at offset 0.

## Perf evaluation

- The implementation opens two hardware instruction events on the held child:
  user-only (flags `4195`) and kernel-only (flags `4179`), then reads 8 bytes
  from each after `wait4` reap and before `close`. **Read-after-reap is final**;
  no pre-reap read needed. On this host (`perf_event_paranoid=1`) both counters
  open and report live.
- Attr zeroing is a 128-byte `[0; 128]` array written with little-endian
  stores; passing it as `@ptr mut attr` to the fixed-arity `syscall`
  declaration works.
- Independent open/failure behavior (including `EACCES=13`/`EPERM=1` on either
  counter) is unit-tested at the `perf.blood` layer; failures make only that
  counter unavailable, and `instructions_all` is unavailable unless both exist.

## Signal-fd details

- Parent resets inherited `SIGCHLD` to `SIG_DFL` and ignores `SIGPIPE` at
  `main` entry (so a caller's `SIGCHLD=SIG_IGN` cannot auto-reap children and
  a dead held child's release write reports `EPIPE` instead of killing `tm`),
  blocks `SIGINT|SIGTERM|SIGCHLD`, creates
  `signalfd(-1, mask, SFD_CLOEXEC | SFD_NONBLOCK)` before fork, and keeps the
  mask blocked so all three are consumed synchronously through the signalfd.
- Child resets `SIGINT`/`SIGTERM`/`SIGCHLD`/`SIGPIPE` dispositions to `SIG_DFL`
  via `signal(sig, 0)`, stays blocked while reading the one-byte release from
  the sync pipe, drains pending `SIGINT`/`SIGTERM` with zero-timeout
  `sigtimedwait`, unblocks with `SIG_UNBLOCK`, then `execvp`s.
- `main` checks `uname(2)` and exits 1 with `tm: unsupported platform: ...`
  unless `sysname == "Linux"` and `machine == "x86_64"`, because syscall
  numbers and struct layouts are x86-64-specific.
- A 0-byte sync-pipe EOF before the release byte exits the child with
  `_exit(127)`. Parent release writes one `'R'` byte then closes the write end.
- `drain_signals` reads 128-byte `signalfd_siginfo` records non-blockingly and
  extracts `ssi_signo`; `poll_signal_fd` polls with `POLLIN` and maps
  `EINTR` to `Interrupted`.

## Run evidence

- Final gate: `blood test` -> `passed=68 failed=0 skipped=0 refused=0`
- `blood check` -> `ok: check`
- `blood lint` -> `ok: 0 lint findings`
- `blood build tm.main -o build/tm` -> `ok: built tm.main -> build/tm`
- `python3 tests/acceptance.py build/tm` -> `Ran 30 tests ... OK`
