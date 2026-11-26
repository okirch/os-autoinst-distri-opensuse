#!/usr/bin/python3
"""
Functional tests for mcelog, the machine check log daemon and decoder.

The daemon tests inject corrected machine checks in software with the
kernel's mce-inject module (debugfs, flags=sw). The kernel sends each
record through its MCE log to /dev/mcelog, and the daemon must log it with
its bank, status and address. No real machine check is raised, and no
uncorrected error is injected, because that stops the system.

The decoder tests give fixed kernel log lines to "mcelog --ascii" with a
fixed CPU type. Their results do not depend on the CPU of the host.

The systemd unit of mcelog does not start in a virtual machine
(ConditionVirtualization=false). In a virtual machine the test adds a
drop-in that clears this condition, and removes it at the end.

Usage:
    sudo python3 -m pytest test_mcelog.py -v

References:
    Linux             Documentation/admin-guide/ras.rst (mce-inject)
    Linux             arch/x86/kernel/cpu/mce/inject.c
    mcelog            https://github.com/andikleen/mcelog
"""

import os
import platform
import subprocess
import time
from subprocess import PIPE

import pytest

INJECT_DIR = "/sys/kernel/debug/mce-inject"
DROPIN_DIR = "/etc/systemd/system/mcelog.service.d"
DROPIN = os.path.join(DROPIN_DIR, "zz-openqa-test.conf")
WAIT_SECONDS = 20

# A corrected memory read error: VAL, EN, MISCV, ADDRV set; MCA code 0x0090.
CORRECTED_STATUS = "9c00000000000090"


# -- helpers --

def run(cmd, stdin_data=None, check=True, timeout=60):
    """Run a command and return CompletedProcess."""
    return subprocess.run(
        cmd, input=stdin_data, stdout=PIPE, stderr=PIPE,
        universal_newlines=True, check=check, timeout=timeout,
    )


def write(path, value):
    """Write VALUE to PATH with a newline, as echo does.

    The mce-inject "flags" file removes the last byte of a write, so the
    value must end with a newline.
    """
    with open(path, "w") as f:
        f.write(value + "\n")


def journal_cursor():
    """Return the cursor of the last journal entry."""
    out = run(["journalctl", "-n", "0", "--show-cursor", "--no-pager"]).stdout
    for line in out.splitlines():
        if line.startswith("-- cursor:"):
            return line.split(":", 1)[1].strip()
    pytest.fail("journalctl gave no cursor:\n" + out)


def daemon_log(cursor):
    """Return what the mcelog unit logged after CURSOR."""
    return run(["journalctl", "-u", "mcelog", "-o", "cat", "--no-pager",
                "--after-cursor", cursor]).stdout


def inject(bank, status, addr, cpu=0):
    """Inject one machine check record in software on CPU at BANK.

    The write to "bank" starts the injection, so it comes last.
    """
    write(os.path.join(INJECT_DIR, "flags"), "sw")
    write(os.path.join(INJECT_DIR, "cpu"), str(cpu))
    write(os.path.join(INJECT_DIR, "status"), "0x" + status)
    write(os.path.join(INJECT_DIR, "addr"), "0x%x" % addr)
    write(os.path.join(INJECT_DIR, "misc"), "0")
    write(os.path.join(INJECT_DIR, "bank"), str(bank))


def records(text):
    """Split the daemon log into records, one per "MCE n" header.

    Return a list of dicts with the keys bank, status, addr (lower case
    hex strings without 0x, or None).
    """
    found = []
    current = None
    for line in text.splitlines():
        words = line.split()
        if not words:
            continue
        if words[0] == "MCE" and len(words) == 2 and words[1].isdigit():
            current = {"bank": None, "status": None, "addr": None}
            found.append(current)
        elif current is None:
            continue
        elif words[0] == "CPU" and "BANK" in words:
            current["bank"] = words[words.index("BANK") + 1]
        elif words[0] == "STATUS" and len(words) > 1:
            current["status"] = words[1].lower()
        if current is not None and "ADDR" in words:
            current["addr"] = words[words.index("ADDR") + 1].lower()
    return found


def wait_for_records(cursor, count):
    """Wait until the daemon logged COUNT records after CURSOR."""
    deadline = time.time() + WAIT_SECONDS
    while True:
        found = records(daemon_log(cursor))
        if len(found) >= count or time.time() > deadline:
            return found
        time.sleep(1)


def decode(lines, cpu="skylake_server"):
    """Decode kernel log LINES with mcelog --ascii for CPU type CPU."""
    result = run(["mcelog", "--ascii", "--cpu", cpu], stdin_data="".join(lines))
    return result.stdout


def kernel_lines(cpu, bank, status, mcgstatus=0, addr=None, misc=None):
    """Return the kernel log lines of one machine check, as dmesg shows them.

    The PROCESSOR line names a Skylake server CPU (cpuid 0x50654).
    """
    regs = "TSC 0"
    if addr is not None:
        regs += " ADDR %x" % addr
    if misc is not None:
        regs += " MISC %x" % misc
    return [
        "mce: [Hardware Error]: CPU %d: Machine Check: %d Bank %d: %s\n"
        % (cpu, mcgstatus, bank, status),
        "mce: [Hardware Error]: %s\n" % regs,
        "mce: [Hardware Error]: PROCESSOR 0:50654 TIME 1795697102 SOCKET 0 "
        "APIC %d microcode 2006906\n" % cpu,
    ]


# -- fixtures --

@pytest.fixture(scope="module")
def daemon():
    """Start mcelog with mce-inject loaded; restore the system at the end."""
    if platform.machine() != "x86_64":
        pytest.skip("mce-inject is for x86_64 only")
    if run(["modprobe", "mce-inject"], check=False).returncode != 0:
        pytest.skip("no mce-inject module (CONFIG_X86_MCE_INJECT)")
    if not os.path.ismount("/sys/kernel/debug"):
        run(["mount", "-t", "debugfs", "none", "/sys/kernel/debug"])
    if not os.path.isdir(INJECT_DIR):
        pytest.skip("%s does not exist" % INJECT_DIR)
    if not os.path.exists("/dev/mcelog"):
        pytest.skip("no /dev/mcelog (CONFIG_X86_MCELOG_LEGACY)")

    was_active = run(["systemctl", "is-active", "-q", "mcelog"],
                     check=False).returncode == 0
    virtual = run(["systemd-detect-virt", "-q"], check=False).returncode == 0
    if virtual:
        os.makedirs(DROPIN_DIR, exist_ok=True)
        write(DROPIN, "[Unit]\nConditionVirtualization=\n")
        run(["systemctl", "daemon-reload"])
    # Restore the system also when the start fails.
    try:
        cursor = journal_cursor()
        run(["systemctl", "restart", "mcelog"])
        time.sleep(2)
        yield cursor
    finally:
        if virtual:
            os.remove(DROPIN)
            run(["systemctl", "daemon-reload"])
        if was_active:
            run(["systemctl", "restart", "mcelog"], check=False)
        else:
            run(["systemctl", "stop", "mcelog"], check=False)


# -- daemon tests --

class TestDaemon:

    def test_daemon_active(self, daemon):
        """The daemon runs after the start."""
        result = run(["systemctl", "is-active", "mcelog"], check=False)
        assert result.stdout.strip() == "active", daemon_log(daemon)

    def test_one_corrected_error_logged(self, daemon):
        """One injected corrected error is logged with its bank, status, address."""
        cursor = journal_cursor()
        inject(bank=4, status=CORRECTED_STATUS, addr=0x1234000)
        found = wait_for_records(cursor, 1)
        assert found, "no record logged:\n" + daemon_log(cursor)
        assert found[0] == {"bank": "4", "status": CORRECTED_STATUS,
                            "addr": "1234000"}, daemon_log(cursor)

    def test_several_errors_logged_in_order(self, daemon):
        """Errors on different banks are logged one by one, in order."""
        injected = [(1, 0x2000000), (3, 0x3000000), (5, 0x4000000)]
        cursor = journal_cursor()
        for bank, addr in injected:
            inject(bank=bank, status=CORRECTED_STATUS, addr=addr)
            time.sleep(1)
        found = wait_for_records(cursor, len(injected))
        expected = [{"bank": str(b), "status": CORRECTED_STATUS, "addr": "%x" % a}
                    for b, a in injected]
        assert found == expected, daemon_log(cursor)

    def test_daemon_still_active(self, daemon):
        """The daemon keeps running after the injections."""
        result = run(["systemctl", "is-active", "mcelog"], check=False)
        assert result.stdout.strip() == "active", daemon_log(daemon)


# -- decoder tests --

class TestDecoder:

    def test_memory_controller_corrected(self):
        """A corrected memory read error on a Skylake server is decoded."""
        out = decode(kernel_lines(cpu=0, bank=7, status="8c00004000010090",
                                  addr=0x1234000, misc=0x140000086))
        for text in ("CPU 0 BANK 7", "Corrected error", "MCi_MISC register valid",
                     "MCi_ADDR register valid",
                     "MCA: MEMORY CONTROLLER RD_CHANNEL0_ERR",
                     "Transaction: Memory read error",
                     "STATUS 8c00004000010090 MCGSTATUS 0",
                     "ADDR 1234000", "MISC 140000086",
                     "CPUID Vendor Intel Family 6 Model 85"):
            assert text in out, out

    def test_cache_corrected(self):
        """A corrected level 1 data cache read error is decoded."""
        out = decode(kernel_lines(cpu=2, bank=1, status="9000000000000134",
                                  mcgstatus=5))
        for text in ("CPU 2 BANK 1", "MCG status:RIPV MCIP", "Corrected error",
                     "Error enabled", "MCA: Data CACHE Level-1 Data-Read Error",
                     "STATUS 9000000000000134 MCGSTATUS 5"):
            assert text in out, out

    def test_uncorrected_timer(self):
        """An uncorrected internal timer error with a corrupt context is decoded."""
        out = decode(kernel_lines(cpu=2, bank=3, status="b200000000000400",
                                  mcgstatus=5))
        for text in ("CPU 2 BANK 3", "Uncorrected error", "Error enabled",
                     "Processor context corrupt", "MCA: Internal Timer error",
                     "STATUS b200000000000400 MCGSTATUS 5"):
            assert text in out, out

    def test_generic_cpu_does_not_decode_model_specific(self):
        """With the generic CPU type, mcelog prints the registers only."""
        out = decode(kernel_lines(cpu=0, bank=7, status="8c00004000010090",
                                  addr=0x1234000), cpu="generic")
        assert "STATUS 8c00004000010090" in out, out
        assert "MEMORY CONTROLLER" not in out, out
