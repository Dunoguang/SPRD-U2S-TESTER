// SPDX-License-Identifier: GPL-2.0-only
#include <linux/fs.h>
#include <linux/hrtimer.h>
#include <linux/init.h>
#include <linux/miscdevice.h>
#include <linux/panic.h>
#include <linux/spinlock.h>
#include <linux/string.h>
#include <linux/uaccess.h>

#define CRADLE_TIMEOUT_SEC	30U

static DEFINE_RAW_SPINLOCK(cradle_lock);
static struct hrtimer cradle_timer;
static ktime_t cradle_deadline;
static bool cradle_armed;

static enum hrtimer_restart cradle_expire(struct hrtimer *timer)
{
	unsigned long flags;

	raw_spin_lock_irqsave(&cradle_lock, flags);
	if (ktime_before(ktime_get(), cradle_deadline)) {
		hrtimer_set_expires(timer, cradle_deadline);
		raw_spin_unlock_irqrestore(&cradle_lock, flags);
		return HRTIMER_RESTART;
	}
	raw_spin_unlock_irqrestore(&cradle_lock, flags);

	panic("cradle: heartbeat expired (%u seconds)", CRADLE_TIMEOUT_SEC);
}

static ssize_t cradle_write(struct file *file, const char __user *buf,
			    size_t count, loff_t *ppos)
{
	char command[4];
	unsigned long flags;
	ktime_t now;
	ssize_t ret = sizeof(command);
	bool arm;

	if (count != sizeof(command))
		return -EINVAL;
	if (copy_from_user(command, buf, sizeof(command)))
		return -EFAULT;

	arm = !memcmp(command, "arm\n", sizeof(command));
	if (!arm && memcmp(command, "pet\n", sizeof(command)))
		return -EINVAL;

	raw_spin_lock_irqsave(&cradle_lock, flags);
	now = ktime_get();
	if (arm) {
		if (cradle_armed) {
			ret = -EBUSY;
		} else {
			cradle_armed = true;
			cradle_deadline = ktime_add_ms(now, CRADLE_TIMEOUT_SEC * MSEC_PER_SEC);
			hrtimer_start(&cradle_timer, cradle_deadline, HRTIMER_MODE_ABS_HARD);
		}
	} else if (!cradle_armed) {
		ret = -EINVAL;
	} else if (!ktime_before(now, cradle_deadline)) {
		ret = -ETIME;
	} else {
		/* The timer picks up the renewed deadline when it wakes. */
		cradle_deadline = ktime_add_ms(now, CRADLE_TIMEOUT_SEC * MSEC_PER_SEC);
	}
	raw_spin_unlock_irqrestore(&cradle_lock, flags);

	return ret;
}

static const struct file_operations cradle_fops = {
	.open = nonseekable_open,
	.write = cradle_write,
};

static struct miscdevice cradle_miscdev = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "cradle",
	.fops = &cradle_fops,
	.mode = 0600,
};

static int __init cradle_init(void)
{
	hrtimer_setup(&cradle_timer, cradle_expire, CLOCK_MONOTONIC,
		      HRTIMER_MODE_ABS_HARD);
	return misc_register(&cradle_miscdev);
}
device_initcall(cradle_init);
