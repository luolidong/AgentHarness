"""Opt-in Linux mount/PID isolation and seccomp for trusted signed artifacts.

No fallback. Host binaries and Python runtime are trusted prerequisites.
"""
import ctypes
import errno
import os
from pathlib import Path
import shutil
import sys
import sysconfig

# Deny new sockets (including Unix), descendants, namespace changes, kernel
# interfaces and cross-process access. execve is needed to launch Python;
# the filter remains active across exec. This is not a syscall allowlist.
_DENIED = (
    "socket", "socketpair", "socketcall", "clone", "clone3", "fork", "vfork",
    "unshare", "setns", "mount", "umount2", "pivot_root", "chroot",
    "open_tree", "move_mount", "mount_setattr", "fsopen", "fsconfig", "fsmount", "fspick",
    "ptrace", "process_vm_readv", "process_vm_writev", "pidfd_getfd",
    "bpf", "perf_event_open", "keyctl", "add_key", "request_key",
    "io_uring_setup", "io_uring_enter", "io_uring_register",
    "open_by_handle_at", "name_to_handle_at", "userfaultfd",
)


def export_filter(fd):
    try:
        lib=ctypes.CDLL("libseccomp.so.2")
        lib.seccomp_init.argtypes=[ctypes.c_uint32]
        lib.seccomp_init.restype=ctypes.c_void_p
        lib.seccomp_release.argtypes=[ctypes.c_void_p]
        lib.seccomp_syscall_resolve_name.argtypes=[ctypes.c_char_p]
        lib.seccomp_syscall_resolve_name.restype=ctypes.c_int
        lib.seccomp_rule_add.argtypes=[ctypes.c_void_p,ctypes.c_uint32,ctypes.c_int,ctypes.c_uint]
        lib.seccomp_rule_add.restype=ctypes.c_int
        lib.seccomp_export_bpf.argtypes=[ctypes.c_void_p,ctypes.c_int]
        lib.seccomp_export_bpf.restype=ctypes.c_int
        ctx=lib.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
        if not ctx:
            raise RuntimeError("seccomp initialization failed")
        try:
            for name in _DENIED:
                nr=lib.seccomp_syscall_resolve_name(name.encode("ascii"))
                if nr<0:
                    if name in ("socket","socketpair","clone","unshare","setns"):
                        raise RuntimeError("required syscall rule unavailable")
                    continue
                if lib.seccomp_rule_add(ctx,0x00050000|errno.EPERM,nr,0)!=0:
                    raise RuntimeError("seccomp rule failed")
            if lib.seccomp_export_bpf(ctx,fd)!=0:
                raise RuntimeError("seccomp export failed")
        finally:
            lib.seccomp_release(ctx)
        os.lseek(fd,0,os.SEEK_SET)
    except (OSError,AttributeError):
        raise RuntimeError("restricted plugin requires libseccomp") from None


def command(root, artifact, filter_fd):
    # Resolve a Host-controlled binary from system directories, not PATH.
    bwrap=shutil.which("bwrap",path="/usr/bin:/bin")
    if not bwrap or os.geteuid()==0:
        raise RuntimeError("restricted plugin requires non-root Linux bubblewrap")
    base=Path(sys.base_prefix).resolve()
    python=Path(sys.executable).resolve()
    if base==Path("/") or not python.is_relative_to(base):
        raise RuntimeError("unsupported restricted Python runtime")
    source=Path(__file__).resolve().parent.parent
    app=root/"restricted-app";app.mkdir()
    # Expose only the two framework code packages, not the source checkout,
    # deployment config, database, tokens or arbitrary site packages.
    for package in ("harness_core","harness_sdk"):
        for path in (source/package).rglob("*.py"):
            if path.is_symlink() or not path.is_file() or any(
                    parent.is_symlink() for parent in path.parents if parent!=source and parent.is_relative_to(source)):
                raise RuntimeError("restricted framework source must be regular files")
            target=app/path.relative_to(source)
            target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(path,target)
    argv=[bwrap,"--unshare-user","--unshare-pid","--unshare-ipc","--unshare-uts",
          "--die-with-parent","--cap-drop","ALL","--clearenv",
          "--setenv","LANG","C","--setenv","HOME","/tmp","--setenv","TMPDIR","/tmp",
          "--dev","/dev","--size","16777216","--tmpfs","/tmp"]
    stdlib=Path(sysconfig.get_path("stdlib")).resolve()
    if not stdlib.is_relative_to(base):
        raise RuntimeError("unsupported restricted standard library location")
    # Mount the interpreter and standard library, not the whole Python prefix.
    runtime_mounts=["--ro-bind",str(python),str(python),"--ro-bind",str(stdlib),str(stdlib)]
    for libpython in sorted((base/"lib").glob("libpython*.so*")):
        if libpython.is_file():
            runtime_mounts += ["--ro-bind",str(libpython),str(libpython)]
    # System dynamic loader and libraries; intentionally no host /etc, /proc,
    # /home, /run, project or credential mount. Runtime/library trees must be
    # dedicated trusted software installations without confidential files.
    for path in ("/lib","/lib64","/usr/lib","/usr/lib64"):
        if Path(path).is_dir():
            argv += ["--ro-bind",path,path]
    argv += runtime_mounts
    for path in (stdlib/"site-packages",stdlib/"dist-packages",Path("/usr/lib/python3/dist-packages")):
        if path.is_dir() and (path.is_relative_to(stdlib) or path.is_relative_to("/usr/lib")):
            argv += ["--size","1048576","--tmpfs",str(path),"--remount-ro",str(path)]
    argv += ["--ro-bind",str(app),"/app","--ro-bind",str(artifact),"/artifact.zip",
             "--remount-ro","/","--chdir","/tmp","--seccomp",str(filter_fd),"--",
             str(python),"-I","-S","-B","/app/harness_sdk/_signed_runner.py","/artifact.zip"]
    return argv
