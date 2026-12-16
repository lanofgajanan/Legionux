// SPDX-License-Identifier: GPL-2.0
/*
 * legion_wmi_ext.c - Companion WMI/ACPI bridge for Lenovo Legion laptops
 *
 * Exposes Lenovo GameZone WMI, Lenovo Other Method WMI, and VPC2004 ACPI
 * controls not yet exposed by stock lenovo_wmi_* drivers, without relying on
 * DMI serial/product_name strings (safe on systems with corrupted/INVALID DMI).
 *
 * Coexists alongside lenovo_wmi_gamezone, lenovo_wmi_other, and ideapad_laptop.
 */

#include <linux/acpi.h>
#include <linux/init.h>
#include <linux/kernel.h>
#include <linux/kobject.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/slab.h>
#include <linux/sysfs.h>
#include <linux/wmi.h>

MODULE_AUTHOR("LegionCtl Project");
MODULE_DESCRIPTION("Companion Lenovo Legion WMI/ACPI Hardware Bridge");
MODULE_LICENSE("GPL");

#define LEGION_GAMEZONE_GUID	"887B54E3-DDDC-4B2C-8B88-68A26A8835D0"
#define LEGION_OTHER_GUID	"DC2A8805-3A8C-41BA-A6F7-092E0089CD3B"
#define LEGION_FAN_METHOD_GUID	"92549549-4BDE-4F06-AC04-CE8BF898DBAA"

/* LENOVO_GAMEZONE_DATA WMI Method IDs */
#define GZ_IS_SUPPORT_WINKEY	20
#define GZ_GET_WINKEY_STATUS	21
#define GZ_SET_WINKEY_STATUS	22
#define GZ_IS_SUPPORT_TP	23
#define GZ_GET_TP_STATUS	24
#define GZ_SET_TP_STATUS	25
#define GZ_IS_SUPPORT_GSYNC	40
#define GZ_GET_GSYNC_STATUS	41
#define GZ_SET_GSYNC_STATUS	42
#define GZ_IS_SUPPORT_OD	49
#define GZ_GET_OD_STATUS	50
#define GZ_SET_OD_STATUS	51
#define GZ_SET_SMARTFAN_MODE	44
#define GZ_GET_SMARTFAN_MODE	45
#define GZ_IS_SUPPORT_IGPU	63
#define GZ_GET_IGPU_STATUS	64
#define GZ_SET_IGPU_STATUS	65

/* LENOVO_FAN_METHOD WMI Method IDs */
#define FAN_GET_FULLSPEED	1
#define FAN_SET_FULLSPEED	2
#define FAN_SET_TABLE		6

/* LENOVO_OTHER_METHOD WMI Method IDs */
#define OTHER_GET_FEATURE_VALUE	17
#define OTHER_SET_FEATURE_VALUE	18

/* LENOVO_OTHER_METHOD CapabilityIDs (from reverse-engineered Legion protocol) */
#define CAP_IGPU_MODE		0x00010000U
#define CAP_FLIP_TO_START	0x00030000U
#define CAP_OVERDRIVE		0x001A0000U
#define CAP_CPU_TEMP_LIMIT	0x0104FF00U
#define CAP_APU_SPPT_LIMIT	0x0105FF00U
#define CAP_CPU_CROSS_LOAD	0x0106FF00U
#define CAP_GPU_POWER_BOOST	0x0201FF00U
#define CAP_GPU_CTGP		0x0202FF00U
#define CAP_GPU_TEMP_LIMIT	0x0203FF00U
#define CAP_GPU_TO_CPU_BOOST	0x020BFF00U
#define CAP_FAN_FULL_SPEED	0x04020000U

/* VPC2004 ACPI Battery commands (SBMC / GBMD) */
#define VPC_SBMC_CONSERVATION_ON	0x03
#define VPC_SBMC_CONSERVATION_OFF	0x05
#define VPC_SBMC_RAPID_CHARGE_ON	0x07
#define VPC_SBMC_RAPID_CHARGE_OFF	0x08
#define VPC_GBMD_RAPID_CHARGE_BIT	BIT(2)
#define VPC_GBMD_CONSERVATION_BIT	BIT(5)

static DEFINE_MUTEX(legion_wmi_lock);
static DEFINE_MUTEX(legion_state_lock);
static struct kobject *legion_kobj;
static acpi_handle vpc_handle;
static u32 raw_feature_id = CAP_FAN_FULL_SPEED;
static u16 active_fan_steps[10] = { 1, 2, 3, 4, 5, 6, 7, 8, 9, 10 };
static u32 cap_sup_gsync;
static u32 cap_sup_igpu;
static u32 cap_sup_od;
static u32 cap_sup_wk;
static u32 cap_sup_tp;

struct wmi_args_1u32 {
	u32 arg0;
} __packed;

struct wmi_args_2u32 {
	u32 arg0;
	u32 arg1;
} __packed;

struct legion_nb_fan_table {
	u8 fstm;	/* 1 = Custom Fan Table */
	u8 fsid;	/* 1 */
	u32 fstl;	/* 10 */
	u16 fss[10];	/* step indices 1..10 */
	u8 pad[38];	/* zero-padded to 64 bytes */
} __packed;

static int eval_wmi_u32(const char *guid, u32 method_id,
			const void *in_buf, size_t in_len, u32 *out_val)
{
	struct acpi_buffer input = {
		.length = in_buf ? in_len : 0,
		.pointer = (void *)in_buf,
	};
	struct acpi_buffer output = { ACPI_ALLOCATE_BUFFER, NULL };
	union acpi_object *obj;
	acpi_status status;
	int ret = 0;

	if (!wmi_has_guid(guid))
		return -ENODEV;

	mutex_lock(&legion_wmi_lock);
	status = wmi_evaluate_method(guid, 0, method_id, &input, &output);
	mutex_unlock(&legion_wmi_lock);

	if (ACPI_FAILURE(status))
		return -EIO;

	obj = output.pointer;
	if (!obj) {
		if (out_val)
			*out_val = 0;
		return 0;
	}

	if (obj->type == ACPI_TYPE_INTEGER) {
		if (out_val)
			*out_val = (u32)obj->integer.value;
	} else if (obj->type == ACPI_TYPE_BUFFER && obj->buffer.length >= 4) {
		if (out_val)
			*out_val = *(u32 *)obj->buffer.pointer;
	} else if (out_val) {
		ret = -EINVAL;
	}

	kfree(obj);
	return ret;
}

static int gz_get(u32 method_id, u32 *val)
{
	return eval_wmi_u32(LEGION_GAMEZONE_GUID, method_id, NULL, 0, val);
}

static int gz_set(u32 method_id, u32 val)
{
	struct wmi_args_2u32 args = { .arg0 = val, .arg1 = 0 };

	return eval_wmi_u32(LEGION_GAMEZONE_GUID, method_id, &args, sizeof(args), NULL);
}

static void ensure_custom_mode(void)
{
	u32 mode = 0;

	if (gz_get(GZ_GET_SMARTFAN_MODE, &mode) != 0 || mode != 0xFFU)
		gz_set(GZ_SET_SMARTFAN_MODE, 0xFFU);
}

static u32 resolve_cap_id(u32 cap_id, bool for_write)
{
	u32 mode = 0;

	if ((cap_id & 0x0000FF00U) != 0x0000FF00U)
		return cap_id;

	if (for_write)
		return cap_id;

	if (gz_get(GZ_GET_SMARTFAN_MODE, &mode) == 0 && mode != 0)
		return (cap_id & 0xFFFF00FFU) | ((mode & 0xFFU) << 8);

	return cap_id;
}

static int other_get_feature(u32 cap_id, u32 *val)
{
	struct wmi_args_2u32 args = {
		.arg0 = resolve_cap_id(cap_id, false),
		.arg1 = 0,
	};

	return eval_wmi_u32(LEGION_OTHER_GUID, OTHER_GET_FEATURE_VALUE,
			    &args, sizeof(args), val);
}

static int other_set_feature(u32 cap_id, u32 val)
{
	struct wmi_args_2u32 args = {
		.arg0 = resolve_cap_id(cap_id, true),
		.arg1 = val,
	};
	u32 out = 0;

	return eval_wmi_u32(LEGION_OTHER_GUID, OTHER_SET_FEATURE_VALUE,
			    &args, sizeof(args), &out);
}

static acpi_status find_vpc_cb(acpi_handle handle, u32 lvl, void *ctx, void **rv)
{
	vpc_handle = handle;
	return AE_CTRL_TERMINATE;
}

static int vpc_get_gbmd(u64 *out_val)
{
	acpi_status status;

	if (!vpc_handle)
		return -ENODEV;

	mutex_lock(&legion_wmi_lock);
	status = acpi_evaluate_integer(vpc_handle, "GBMD", NULL, out_val);
	mutex_unlock(&legion_wmi_lock);

	return ACPI_FAILURE(status) ? -EIO : 0;
}

static int vpc_call_sbmc(u64 cmd)
{
	union acpi_object arg = {
		.type = ACPI_TYPE_INTEGER,
		.integer.value = cmd,
	};
	struct acpi_object_list params = {
		.count = 1,
		.pointer = &arg,
	};
	acpi_status status;

	if (!vpc_handle)
		return -ENODEV;

	mutex_lock(&legion_wmi_lock);
	status = acpi_evaluate_object(vpc_handle, "SBMC", &params, NULL);
	mutex_unlock(&legion_wmi_lock);

	return ACPI_FAILURE(status) ? -EIO : 0;
}

/* Helper macro for simple LENOVO_OTHER_METHOD CapabilityID attributes */
#define DEFINE_OTHER_CAP_ATTR(_name, _cap_id, _min, _max)			\
static ssize_t _name##_show(struct kobject *kobj, struct kobj_attribute *attr,	\
			    char *buf)						\
{										\
	u32 val = 0;								\
	int ret = other_get_feature(_cap_id, &val);				\
	if (ret)								\
		return ret;							\
	return sysfs_emit(buf, "%u\n", val);					\
}										\
static ssize_t _name##_store(struct kobject *kobj, struct kobj_attribute *attr,	\
			     const char *buf, size_t count)			\
{										\
	u32 val;								\
	int ret;								\
	if (kstrtou32(buf, 0, &val))						\
		return -EINVAL;							\
	if (val < (_min) || val > (_max))					\
		return -ERANGE;							\
	ret = other_set_feature(_cap_id, val);					\
	return ret ? ret : count;						\
}										\
static struct kobj_attribute attr_##_name = __ATTR_RW(_name)

/* Fan Full Speed: LENOVO_OTHER_METHOD (0x04020000) first + LENOVO_FAN_METHOD (1/2) */
static ssize_t fan_full_speed_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u32 val = 0;
	int ret;

	ret = other_get_feature(CAP_FAN_FULL_SPEED, &val);
	if (ret == 0)
		return sysfs_emit(buf, "%u\n", val);

	ret = eval_wmi_u32(LEGION_FAN_METHOD_GUID, FAN_GET_FULLSPEED, NULL, 0, &val);
	if (ret)
		return ret;
	return sysfs_emit(buf, "%u\n", val);
}

static ssize_t fan_full_speed_store(struct kobject *kobj, struct kobj_attribute *attr,
				    const char *buf, size_t count)
{
	struct wmi_args_2u32 args2 = { .arg0 = 0, .arg1 = 0 };
	u32 val, prev_mode = 0;
	int ret1, ret2;

	if (kstrtou32(buf, 0, &val) || val > 1)
		return -EINVAL;

	gz_get(GZ_GET_SMARTFAN_MODE, &prev_mode);
	ensure_custom_mode();

	args2.arg0 = val;
	ret1 = eval_wmi_u32(LEGION_FAN_METHOD_GUID, FAN_SET_FULLSPEED,
			    &args2, sizeof(args2), NULL);
	ret2 = other_set_feature(CAP_FAN_FULL_SPEED, val);

	if (val == 0 && prev_mode != 0 && prev_mode != 0xFFU)
		gz_set(GZ_SET_SMARTFAN_MODE, prev_mode);

	if (ret1 && ret2)
		return ret1;
	return count;
}
static struct kobj_attribute attr_fan_full_speed = __ATTR_RW(fan_full_speed);

/* Fan Table: 10 hardware step indices (1..10) sent via LENOVO_FAN_METHOD Fan_Set_Table (6) */
static ssize_t fan_table_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u16 steps[10];

	mutex_lock(&legion_state_lock);
	memcpy(steps, active_fan_steps, sizeof(steps));
	mutex_unlock(&legion_state_lock);

	return sysfs_emit(buf, "%u %u %u %u %u %u %u %u %u %u\n",
			  steps[0], steps[1], steps[2], steps[3], steps[4],
			  steps[5], steps[6], steps[7], steps[8], steps[9]);
}

static ssize_t fan_table_store(struct kobject *kobj, struct kobj_attribute *attr,
			       const char *buf, size_t count)
{
	char kbuf[128];
	char *p, *tok;
	u16 steps[10];
	u32 fstm_mode = 0;
	bool is_auto = false;
	int n = 0;
	int i, ret;
	struct wmi_args_2u32 fs_off = { .arg0 = 0, .arg1 = 0 };
	struct legion_nb_fan_table tbl;

	if (count == 0 || count >= sizeof(kbuf))
		return -EINVAL;

	memcpy(kbuf, buf, count);
	kbuf[count] = '\0';
	p = strim(kbuf);

	for (i = 0; p[i]; i++) {
		if (p[i] == ',')
			p[i] = ' ';
	}

	if (strcmp(p, "auto") == 0 || strcmp(p, "reset") == 0 || strcmp(p, "0") == 0) {
		is_auto = true;
		for (i = 0; i < 10; i++)
			steps[i] = (u16)(i + 1);
	} else {
		while ((tok = strsep(&p, " \t")) != NULL) {
			u16 val;

			if (*tok == '\0')
				continue;
			if (n >= 10 || kstrtou16(tok, 10, &val))
				return -EINVAL;
			if (val < 1)
				val = 1;
			if (val > 10)
				val = 10;
			steps[n++] = val;
		}
		if (n == 1) {
			for (i = 1; i < 10; i++)
				steps[i] = steps[0];
		} else if (n != 10) {
			return -EINVAL;
		}
	}

	ensure_custom_mode();
	eval_wmi_u32(LEGION_FAN_METHOD_GUID, FAN_SET_FULLSPEED,
		     &fs_off, sizeof(fs_off), NULL);
	other_set_feature(CAP_FAN_FULL_SPEED, 0);

	BUILD_BUG_ON(sizeof(tbl) != 64);
	memset(&tbl, 0, sizeof(tbl));
	if (is_auto) {
		tbl.fstm = 1;
	} else {
		other_get_feature(0x02080000U, &fstm_mode);
		tbl.fstm = fstm_mode ? (u8)fstm_mode : 0xFFU;
	}
	tbl.fsid = 1;
	tbl.fstl = 10;
	for (i = 0; i < 10; i++)
		tbl.fss[i] = steps[i];

	ret = eval_wmi_u32(LEGION_FAN_METHOD_GUID, FAN_SET_TABLE,
			   &tbl, sizeof(tbl), NULL);
	if (ret)
		return ret;

	mutex_lock(&legion_state_lock);
	memcpy(active_fan_steps, steps, sizeof(active_fan_steps));
	mutex_unlock(&legion_state_lock);
	return count;
}
static struct kobj_attribute attr_fan_table = __ATTR_RW(fan_table);

DEFINE_OTHER_CAP_ATTR(flip_to_start, CAP_FLIP_TO_START, 0, 1);
DEFINE_OTHER_CAP_ATTR(cpu_temp_limit, CAP_CPU_TEMP_LIMIT, 60, 105);
DEFINE_OTHER_CAP_ATTR(apu_sppt_limit, CAP_APU_SPPT_LIMIT, 10, 200);
DEFINE_OTHER_CAP_ATTR(cpu_cross_load, CAP_CPU_CROSS_LOAD, 10, 200);
DEFINE_OTHER_CAP_ATTR(gpu_power_boost, CAP_GPU_POWER_BOOST, 0, 50);
DEFINE_OTHER_CAP_ATTR(gpu_ctgp, CAP_GPU_CTGP, 20, 175);
DEFINE_OTHER_CAP_ATTR(gpu_temp_limit, CAP_GPU_TEMP_LIMIT, 65, 95);
DEFINE_OTHER_CAP_ATTR(gpu_to_cpu_boost, CAP_GPU_TO_CPU_BOOST, 0, 50);

/* GameZone attributes: gsync_status, igpu_mode, overdrive, win_key_lock, touchpad_lock */
#define DEFINE_GZ_ATTR(_name, _get_id, _set_id, _min, _max)			\
static ssize_t _name##_show(struct kobject *kobj, struct kobj_attribute *attr,	\
			    char *buf)						\
{										\
	u32 val = 0;								\
	int ret = gz_get(_get_id, &val);					\
	if (ret)								\
		return ret;							\
	return sysfs_emit(buf, "%u\n", val);					\
}										\
static ssize_t _name##_store(struct kobject *kobj, struct kobj_attribute *attr,	\
			     const char *buf, size_t count)			\
{										\
	u32 val;								\
	int ret;								\
	if (kstrtou32(buf, 0, &val))						\
		return -EINVAL;							\
	if (val < (_min) || val > (_max))					\
		return -ERANGE;							\
	ret = gz_set(_set_id, val);						\
	return ret ? ret : count;						\
}										\
static struct kobj_attribute attr_##_name = __ATTR_RW(_name)

DEFINE_GZ_ATTR(gsync_status, GZ_GET_GSYNC_STATUS, GZ_SET_GSYNC_STATUS, 0, 1);

static ssize_t win_key_lock_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u32 val = 0;
	int ret;

	if (!cap_sup_wk)
		return sysfs_emit(buf, "0\n");
	ret = gz_get(GZ_GET_WINKEY_STATUS, &val);
	if (ret)
		return ret;
	return sysfs_emit(buf, "%u\n", val);
}

static ssize_t win_key_lock_store(struct kobject *kobj, struct kobj_attribute *attr,
				  const char *buf, size_t count)
{
	u32 val, rb = 0;
	int ret;

	if (kstrtou32(buf, 0, &val) || val > 1)
		return -EINVAL;
	if (!cap_sup_wk)
		return -EOPNOTSUPP;
	ret = gz_set(GZ_SET_WINKEY_STATUS, val);
	if (ret)
		return ret;
	if (gz_get(GZ_GET_WINKEY_STATUS, &rb) == 0 && rb == val)
		return count;
	return -EOPNOTSUPP;
}
static struct kobj_attribute attr_win_key_lock = __ATTR_RW(win_key_lock);

static ssize_t touchpad_lock_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u32 val = 0;
	int ret;

	if (!cap_sup_tp)
		return sysfs_emit(buf, "0\n");
	ret = gz_get(GZ_GET_TP_STATUS, &val);
	if (ret)
		return ret;
	return sysfs_emit(buf, "%u\n", val);
}

static ssize_t touchpad_lock_store(struct kobject *kobj, struct kobj_attribute *attr,
				   const char *buf, size_t count)
{
	u32 val, rb = 0;
	int ret;

	if (kstrtou32(buf, 0, &val) || val > 1)
		return -EINVAL;
	if (!cap_sup_tp)
		return -EOPNOTSUPP;
	ret = gz_set(GZ_SET_TP_STATUS, val);
	if (ret)
		return ret;
	if (gz_get(GZ_GET_TP_STATUS, &rb) == 0 && rb == val)
		return count;
	return -EOPNOTSUPP;
}
static struct kobj_attribute attr_touchpad_lock = __ATTR_RW(touchpad_lock);

/* iGPU Mode: try GameZone if supported, fall back to LENOVO_OTHER_METHOD CAP_IGPU_MODE */
static ssize_t igpu_mode_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u32 val = 0;
	int ret;

	if (cap_sup_igpu) {
		ret = gz_get(GZ_GET_IGPU_STATUS, &val);
		if (ret == 0)
			return sysfs_emit(buf, "%u\n", val);
	}
	ret = other_get_feature(CAP_IGPU_MODE, &val);
	if (ret)
		return ret;
	return sysfs_emit(buf, "%u\n", val);
}

static ssize_t igpu_mode_store(struct kobject *kobj, struct kobj_attribute *attr,
			       const char *buf, size_t count)
{
	u32 val;
	int ret;

	if (kstrtou32(buf, 0, &val) || val > 2)
		return -EINVAL;

	if (cap_sup_igpu) {
		ret = gz_set(GZ_SET_IGPU_STATUS, val);
		if (ret == 0)
			return count;
	}
	ret = other_set_feature(CAP_IGPU_MODE, val);
	return ret ? ret : count;
}
static struct kobj_attribute attr_igpu_mode = __ATTR_RW(igpu_mode);

/* Panel Overdrive: try GameZone first, fall back to LENOVO_OTHER_METHOD CAP_OVERDRIVE */
static ssize_t overdrive_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u32 val = 0;
	int ret;

	ret = gz_get(GZ_GET_OD_STATUS, &val);
	if (ret == 0 && (cap_sup_od || val != 0))
		return sysfs_emit(buf, "%u\n", val);

	ret = other_get_feature(CAP_OVERDRIVE, &val);
	if (ret == 0)
		return sysfs_emit(buf, "%u\n", val);

	ret = gz_get(GZ_GET_OD_STATUS, &val);
	if (ret == 0)
		return sysfs_emit(buf, "%u\n", val);

	return ret;
}

static ssize_t overdrive_store(struct kobject *kobj, struct kobj_attribute *attr,
			       const char *buf, size_t count)
{
	u32 val, rb = 0;
	int ret;

	if (kstrtou32(buf, 0, &val) || val > 1)
		return -EINVAL;

	ret = gz_set(GZ_SET_OD_STATUS, val);
	if (ret == 0 && gz_get(GZ_GET_OD_STATUS, &rb) == 0 && rb == val)
		return count;

	ret = other_set_feature(CAP_OVERDRIVE, val);
	if (ret == 0 && other_get_feature(CAP_OVERDRIVE, &rb) == 0 && rb == val)
		return count;

	return -EOPNOTSUPP;
}
static struct kobj_attribute attr_overdrive = __ATTR_RW(overdrive);

/* Rapid Charge via VPC2004 ACPI GBMD / SBMC */
static ssize_t rapid_charge_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u64 gbmd = 0;
	int ret = vpc_get_gbmd(&gbmd);

	if (ret)
		return ret;
	return sysfs_emit(buf, "%u\n", (gbmd & VPC_GBMD_RAPID_CHARGE_BIT) ? 1 : 0);
}

static ssize_t rapid_charge_store(struct kobject *kobj, struct kobj_attribute *attr,
				  const char *buf, size_t count)
{
	u32 val;
	int ret;

	if (kstrtou32(buf, 0, &val) || val > 1)
		return -EINVAL;

	if (val == 1) {
		/* Lenovo firmware requires conservation mode off before rapid charge on */
		vpc_call_sbmc(VPC_SBMC_CONSERVATION_OFF);
		ret = vpc_call_sbmc(VPC_SBMC_RAPID_CHARGE_ON);
	} else {
		ret = vpc_call_sbmc(VPC_SBMC_RAPID_CHARGE_OFF);
	}
	return ret ? ret : count;
}
static struct kobj_attribute attr_rapid_charge = __ATTR_RW(rapid_charge);

/* Generic WMI Feature ID probe/writer for LENOVO_OTHER_METHOD */
static ssize_t feature_id_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u32 id;

	mutex_lock(&legion_state_lock);
	id = raw_feature_id;
	mutex_unlock(&legion_state_lock);
	return sysfs_emit(buf, "0x%08x\n", id);
}

static ssize_t feature_id_store(struct kobject *kobj, struct kobj_attribute *attr,
				const char *buf, size_t count)
{
	u32 val;

	if (kstrtou32(buf, 0, &val))
		return -EINVAL;
	mutex_lock(&legion_state_lock);
	raw_feature_id = val;
	mutex_unlock(&legion_state_lock);
	return count;
}
static struct kobj_attribute attr_feature_id = __ATTR_RW(feature_id);

static ssize_t feature_value_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	u32 id, val = 0;
	int ret;

	mutex_lock(&legion_state_lock);
	id = raw_feature_id;
	mutex_unlock(&legion_state_lock);

	ret = other_get_feature(id, &val);
	if (ret)
		return ret;
	return sysfs_emit(buf, "%u\n", val);
}

static ssize_t feature_value_store(struct kobject *kobj, struct kobj_attribute *attr,
				   const char *buf, size_t count)
{
	u32 id, val;
	int ret;

	if (kstrtou32(buf, 0, &val))
		return -EINVAL;

	mutex_lock(&legion_state_lock);
	id = raw_feature_id;
	mutex_unlock(&legion_state_lock);

	ret = other_set_feature(id, val);
	return ret ? ret : count;
}
static struct kobj_attribute attr_feature_value = __ATTR_RW(feature_value);

static void probe_gz_caps(void)
{
	gz_get(GZ_IS_SUPPORT_GSYNC, &cap_sup_gsync);
	gz_get(GZ_IS_SUPPORT_IGPU, &cap_sup_igpu);
	gz_get(GZ_IS_SUPPORT_OD, &cap_sup_od);
	gz_get(GZ_IS_SUPPORT_WINKEY, &cap_sup_wk);
	gz_get(GZ_IS_SUPPORT_TP, &cap_sup_tp);
}

/* Capabilities summary */
static ssize_t capabilities_show(struct kobject *kobj, struct kobj_attribute *attr, char *buf)
{
	return sysfs_emit(buf,
		"gamezone_guid=%d\n"
		"other_guid=%d\n"
		"fan_method_guid=%d\n"
		"vpc_acpi=%d\n"
		"support_gsync=%u\n"
		"support_igpu=%u\n"
		"support_overdrive=%u\n"
		"support_winkey=%u\n"
		"support_touchpad=%u\n",
		wmi_has_guid(LEGION_GAMEZONE_GUID) ? 1 : 0,
		wmi_has_guid(LEGION_OTHER_GUID) ? 1 : 0,
		wmi_has_guid(LEGION_FAN_METHOD_GUID) ? 1 : 0,
		vpc_handle ? 1 : 0,
		cap_sup_gsync, cap_sup_igpu, cap_sup_od, cap_sup_wk, cap_sup_tp);
}
static struct kobj_attribute attr_capabilities = __ATTR_RO(capabilities);

static struct attribute *legion_attrs[] = {
	&attr_capabilities.attr,
	&attr_fan_full_speed.attr,
	&attr_fan_table.attr,
	&attr_overdrive.attr,
	&attr_gsync_status.attr,
	&attr_igpu_mode.attr,
	&attr_rapid_charge.attr,
	&attr_flip_to_start.attr,
	&attr_win_key_lock.attr,
	&attr_touchpad_lock.attr,
	&attr_cpu_temp_limit.attr,
	&attr_apu_sppt_limit.attr,
	&attr_cpu_cross_load.attr,
	&attr_gpu_power_boost.attr,
	&attr_gpu_ctgp.attr,
	&attr_gpu_temp_limit.attr,
	&attr_gpu_to_cpu_boost.attr,
	&attr_feature_id.attr,
	&attr_feature_value.attr,
	NULL,
};

static const struct attribute_group legion_attr_group = {
	.attrs = legion_attrs,
};

static int __init legion_wmi_ext_init(void)
{
	int ret;

	acpi_get_devices("VPC2004", find_vpc_cb, NULL, NULL);
	probe_gz_caps();

	legion_kobj = kobject_create_and_add("legion_wmi_ext", kernel_kobj);
	if (!legion_kobj)
		return -ENOMEM;

	ret = sysfs_create_group(legion_kobj, &legion_attr_group);
	if (ret) {
		kobject_put(legion_kobj);
		return ret;
	}

	pr_info("legion_wmi_ext: loaded (gamezone=%d other=%d vpc=%d)\n",
		wmi_has_guid(LEGION_GAMEZONE_GUID),
		wmi_has_guid(LEGION_OTHER_GUID),
		vpc_handle != NULL);
	return 0;
}

static void __exit legion_wmi_ext_exit(void)
{
	sysfs_remove_group(legion_kobj, &legion_attr_group);
	kobject_put(legion_kobj);
	pr_info("legion_wmi_ext: unloaded\n");
}

module_init(legion_wmi_ext_init);
module_exit(legion_wmi_ext_exit);
