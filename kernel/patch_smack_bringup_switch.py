#!/usr/bin/env python3
"""Add the vendor kernel's /sys/fs/smackfs/bringup-switch to a mainline Smack.

The head-unit firmware (/etc/smack_setup.sh) writes 1 to /sys/fs/smackfs/bringup-switch on
vehicles that are not UNECE R155 variants ("[SMACK] Not UNECE vehicle, Switch to permissive
mode").  Mainline Linux has no such file, so on a mainline kernel the firmware's rule set would
stay enforcing where the real unit is permissive.  This adds the switch: when set, Smack access
checks grant access (labels, rules and smackfs keep working).

Usage: patch_smack_bringup_switch.py <kernel-source-dir>
"""
import re, sys
src = sys.argv[1]

def patch(path, fn):
    p = f"{src}/{path}"; s = open(p).read(); n = fn(s)
    assert n != s, f"no change applied to {path}"
    open(p, "w").write(n); print(f"patched {path}")

def smack_h(s):
    anchor = "extern int smack_enabled __initdata;"
    assert anchor in s
    return s.replace(anchor, anchor + "\nextern int smack_bringup_switch;", 1)

def access_c(s):
    m = re.search(r"\nint smk_access\(struct smack_known \*subject,[^{]*\{\n(?:\t[^\n]*;\n)+", s)
    assert m, "smk_access prologue not found"
    s = s[:m.end()] + "\n\tif (smack_bringup_switch)\n\t\treturn 0;\n" + s[m.end():]
    m = re.search(r"\nint smk_tskacc\(struct task_smack \*tsp,[^{]*\{\n(?:\t[^\n]*;\n)+", s)
    assert m, "smk_tskacc prologue not found"
    s = s[:m.end()] + "\n\tif (smack_bringup_switch)\n\t\treturn 0;\n" + s[m.end():]
    m = re.search(r"\nint smk_access\(", s)
    return s[:m.start()] + "\n/* vendor \"bringup-switch\": 1 = permissive (see smackfs) */\nint smack_bringup_switch;\n" + s[m.start():]

FOPS = r'''
static ssize_t smk_read_bringup_switch(struct file *filp, char __user *buf,
				       size_t count, loff_t *ppos)
{
	char temp[32];

	if (*ppos != 0)
		return 0;
	sprintf(temp, "%d\n", smack_bringup_switch);
	return simple_read_from_buffer(buf, count, ppos, temp, strlen(temp));
}

static ssize_t smk_write_bringup_switch(struct file *file, const char __user *buf,
					size_t count, loff_t *ppos)
{
	char temp[32];
	int i;

	if (!smack_privileged(CAP_MAC_ADMIN))
		return -EPERM;
	if (count >= sizeof(temp) || count == 0)
		return -EINVAL;
	if (copy_from_user(temp, buf, count) != 0)
		return -EFAULT;
	temp[count] = '\0';
	if (sscanf(temp, "%d", &i) != 1)
		return -EINVAL;
	smack_bringup_switch = !!i;
	pr_info("smack: bringup-switch = %d\n", smack_bringup_switch);
	return count;
}

static const struct file_operations smk_bringup_switch_ops = {
	.read		= smk_read_bringup_switch,
	.write		= smk_write_bringup_switch,
	.llseek		= default_llseek,
};
'''

def smackfs_c(s):
    m = re.search(r"\tSMK_RELABEL_SELF\s*=\s*\d+,[^\n]*\n", s)
    assert m, "enum anchor not found"
    s = s[:m.end()] + "\tSMK_BRINGUP_SWITCH\t= 30,\t/* vendor permissive switch */\n" + s[m.end():]
    m = re.search(r"\nstatic int smk_fill_super\(", s)
    assert m, "smk_fill_super not found"
    s = s[:m.start()] + FOPS + s[m.start():]
    m = re.search(r"\t\t/\* last one \*/\n\t\t\t\{\"\"\}", s)
    assert m, "tree_descr terminator not found"
    entry = "\t\t[SMK_BRINGUP_SWITCH] = {\n\t\t\t\"bringup-switch\", &smk_bringup_switch_ops, S_IRUGO|S_IWUSR},\n"
    return s[:m.start()] + entry + s[m.start():]

patch("security/smack/smack.h", smack_h)
patch("security/smack/smack_access.c", access_c)
patch("security/smack/smackfs.c", smackfs_c)
