// SPDX-License-Identifier: GPL-2.0
/*
 * fpgamixer-pool: the driver of the FPGAmixer port pool (D3, discovery
 * proposal sec. 15.4; the PL half is src/rtl/pcm_pool_link.sv, its windows
 * src/rtl/pcm_pool_regs_axil.sv, the rings' rules
 * docs/architecture_modules.md sec. 2.3).
 *
 * It replaces fpgamixer-link-card and the three Audio Formatters. It does
 * three things:
 *   - at probe, allocates the two rings (dma_alloc_coherent: zeroed, one
 *     contiguous block each, R frames of 1 KB), programs the control window
 *     `poolctl` (the ring addresses, R, the interrupt period K) and enables
 *     the PL's link;
 *   - gives userspace /dev/fpgamixer-pool:
 *       mmap offset 0x0000000  the status window `poolstat`, 4 KB, read-only
 *            offset 0x1000000  the ring into the core, read/write
 *            offset 0x2000000  the ring out of the core, read-only
 *       The rings are mapped as normal non-cacheable memory (what the DMA
 *       API gives on this CPU without a coherent port), so ordinary C code,
 *       memcpy included, works on them; UIO would map them as device memory.
 *       read() blocks until the next interrupt and returns a u32: the
 *       interrupts since this file's last read (more than 1: wake-ups
 *       missed). poll() says POLLIN when there is one. Every bridge opens
 *       it and waits on it; one interrupt wakes them all.
 *   - at remove, disables the link, waits for its AXI traffic to end, then
 *     frees the rings.
 * Nothing here knows about devices or ports: each bridge writes and reads
 * its own ports' slots (libpcmpool, recipes-apps/fpgamixer-bridge-core).
 *
 * Device tree (system-user.dtsi in meta-fpgamixer):
 *   fpgamixer-pool@80016000 {
 *       compatible = "fpgamixer,pcm-pool";
 *       reg = <0x0 0x80016000 0x0 0x1000>,     poolctl
 *             <0x0 0x80017000 0x0 0x1000>;     poolstat
 *       reg-names = "ctl", "stat";
 *       interrupts = <0 89 1>;                 pl_ps_irq0[0], rising edge
 *   };
 * Module parameters: ring_log2 (R = 2^ring_log2 frames, default 10: 1 MB a
 * ring) and irq_period (frames per interrupt, default 48: 1 ms).
 */

#include <linux/delay.h>
#include <linux/dma-mapping.h>
#include <linux/fs.h>
#include <linux/interrupt.h>
#include <linux/io.h>
#include <linux/miscdevice.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/poll.h>
#include <linux/uaccess.h>
#include <linux/wait.h>

/* poolctl (pcm_pool_regs_axil.sv) */
#define CTL_ID          0x000
#define CTL_CONFIG      0x004
#define CTL_ENABLE      0x100
#define CTL_RX_BASE_LO  0x104
#define CTL_RX_BASE_HI  0x108
#define CTL_TX_BASE_LO  0x10C
#define CTL_TX_BASE_HI  0x110
#define CTL_RING_LOG2   0x114
#define CTL_IRQ_PERIOD  0x118
#define CTL_STATE       0x11C          /* bit 0 enabled, bit 1 busy */
#define CTL_ID_VALUE    0x50435001

/* poolstat */
#define STAT_ID         0x000
#define STAT_ID_VALUE   0x50535001

#define FRAME_BYTES     1024           /* 256 slots of 4 bytes */
#define MAP_STATUS      0x0000000ul    /* = pcmpool.h's POOL_MAP_* */
#define MAP_RX          0x1000000ul
#define MAP_TX          0x2000000ul
#define BUSY_WAIT_US    10000          /* an AXI burst lasts ~1 us */

static unsigned int ring_log2 = 10;
module_param(ring_log2, uint, 0444);
MODULE_PARM_DESC(ring_log2, "frames per ring, as a power of 2 (2..16; default 10)");

static unsigned int irq_period = 48;
module_param(irq_period, uint, 0444);
MODULE_PARM_DESC(irq_period, "frames per interrupt (1..65535; default 48 = 1 ms)");

struct fm_pool {
	struct device *dev;
	void __iomem *ctl, *stat;
	resource_size_t stat_phys;
	void *rx, *tx;                 /* kernel addresses of the rings */
	dma_addr_t rx_dma, tx_dma;
	size_t ring_bytes;
	atomic_t irqs;                 /* interrupts since probe */
	wait_queue_head_t wq;
	struct miscdevice misc;
	unsigned int ports;
};

struct fm_pool_file {
	struct fm_pool *pool;
	int seen;                      /* irqs when this file last read */
};

static irqreturn_t fm_pool_irq(int irq, void *arg)
{
	struct fm_pool *pool = arg;

	atomic_inc(&pool->irqs);
	wake_up_interruptible(&pool->wq);
	return IRQ_HANDLED;
}

static int fm_pool_open(struct inode *inode, struct file *f)
{
	struct fm_pool *pool = container_of(f->private_data, struct fm_pool, misc);
	struct fm_pool_file *pf = kzalloc(sizeof(*pf), GFP_KERNEL);

	if (!pf)
		return -ENOMEM;
	pf->pool = pool;
	pf->seen = atomic_read(&pool->irqs);
	f->private_data = pf;
	return 0;
}

static int fm_pool_release(struct inode *inode, struct file *f)
{
	kfree(f->private_data);
	return 0;
}

static ssize_t fm_pool_read(struct file *f, char __user *buf, size_t len, loff_t *off)
{
	struct fm_pool_file *pf = f->private_data;
	struct fm_pool *pool = pf->pool;
	int now;
	u32 n;

	if (len < sizeof(n))
		return -EINVAL;
	if (f->f_flags & O_NONBLOCK) {
		if (atomic_read(&pool->irqs) == pf->seen)
			return -EAGAIN;
	} else if (wait_event_interruptible(pool->wq, atomic_read(&pool->irqs) != pf->seen)) {
		return -ERESTARTSYS;
	}
	now = atomic_read(&pool->irqs);
	n = (u32)(now - pf->seen);
	pf->seen = now;
	if (copy_to_user(buf, &n, sizeof(n)))
		return -EFAULT;
	return sizeof(n);
}

static __poll_t fm_pool_poll(struct file *f, poll_table *wait)
{
	struct fm_pool_file *pf = f->private_data;
	struct fm_pool *pool = pf->pool;

	poll_wait(f, &pool->wq, wait);
	return atomic_read(&pool->irqs) != pf->seen ? EPOLLIN | EPOLLRDNORM : 0;
}

static int fm_pool_mmap(struct file *f, struct vm_area_struct *vma)
{
	struct fm_pool_file *pf = f->private_data;
	struct fm_pool *pool = pf->pool;
	unsigned long off = vma->vm_pgoff << PAGE_SHIFT;
	unsigned long len = vma->vm_end - vma->vm_start;

	switch (off) {
	case MAP_STATUS:
		if (len != PAGE_SIZE || (vma->vm_flags & VM_WRITE))
			return -EINVAL;
		vm_flags_clear(vma, VM_MAYWRITE);
		vm_flags_set(vma, VM_IO | VM_DONTEXPAND | VM_DONTDUMP);
		vma->vm_page_prot = pgprot_noncached(vma->vm_page_prot);
		return io_remap_pfn_range(vma, vma->vm_start, pool->stat_phys >> PAGE_SHIFT,
					  len, vma->vm_page_prot);
	case MAP_RX:
	case MAP_TX:
		if (len > pool->ring_bytes)
			return -EINVAL;
		if (off == MAP_TX) {
			if (vma->vm_flags & VM_WRITE)
				return -EPERM;
			vm_flags_clear(vma, VM_MAYWRITE);
		}
		vma->vm_pgoff = 0;     /* dma_mmap_coherent: the offset into the buffer */
		return dma_mmap_coherent(pool->dev, vma,
					 off == MAP_RX ? pool->rx : pool->tx,
					 off == MAP_RX ? pool->rx_dma : pool->tx_dma,
					 pool->ring_bytes);
	default:
		return -EINVAL;
	}
}

static const struct file_operations fm_pool_fops = {
	.owner   = THIS_MODULE,
	.open    = fm_pool_open,
	.release = fm_pool_release,
	.read    = fm_pool_read,
	.poll    = fm_pool_poll,
	.mmap    = fm_pool_mmap,
	.llseek  = noop_llseek,
};

/* Disable the link and wait until no AXI transaction is in flight. */
static void fm_pool_stop(struct fm_pool *pool)
{
	unsigned int us;

	writel(0, pool->ctl + CTL_ENABLE);
	for (us = 0; us < BUSY_WAIT_US; us += 10) {
		if (!(readl(pool->ctl + CTL_STATE) & 2))
			return;
		udelay(10);
	}
	dev_err(pool->dev, "the link is still busy after %u us\n", BUSY_WAIT_US);
}

static int fm_pool_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct fm_pool *pool;
	struct resource *res;
	u32 id_ctl, id_stat, config;
	int irq, ret;

	if (ring_log2 < 2 || ring_log2 > 16 || !irq_period || irq_period > 65535) {
		dev_err(dev, "ring_log2 %u (2..16) or irq_period %u (1..65535)\n",
			ring_log2, irq_period);
		return -EINVAL;
	}
	pool = devm_kzalloc(dev, sizeof(*pool), GFP_KERNEL);
	if (!pool)
		return -ENOMEM;
	pool->dev = dev;
	init_waitqueue_head(&pool->wq);
	atomic_set(&pool->irqs, 0);

	pool->ctl = devm_platform_ioremap_resource_byname(pdev, "ctl");
	if (IS_ERR(pool->ctl))
		return PTR_ERR(pool->ctl);
	res = platform_get_resource_byname(pdev, IORESOURCE_MEM, "stat");
	if (!res || resource_size(res) < PAGE_SIZE)
		return dev_err_probe(dev, -EINVAL, "no 4 KB stat window\n");
	pool->stat = devm_ioremap_resource(dev, res);
	if (IS_ERR(pool->stat))
		return PTR_ERR(pool->stat);
	pool->stat_phys = res->start;

	id_ctl = readl(pool->ctl + CTL_ID);
	id_stat = readl(pool->stat + STAT_ID);
	if (id_ctl != CTL_ID_VALUE || id_stat != STAT_ID_VALUE)
		return dev_err_probe(dev, -ENODEV, "IDs %08x / %08x, not a port pool\n",
				     id_ctl, id_stat);
	config = readl(pool->ctl + CTL_CONFIG);
	pool->ports = config & 0xFFFF;
	if (((config >> 16) & 0xFF) != 10)
		return dev_err_probe(dev, -ENODEV, "frames of 2^%u bytes, not 1 KB\n",
				     (config >> 16) & 0xFF);

	/* the PL's master has 49 address bits; the PS's DDR is below 2^40 */
	ret = dma_set_mask_and_coherent(dev, DMA_BIT_MASK(40));
	if (ret)
		return dev_err_probe(dev, ret, "DMA mask\n");
	pool->ring_bytes = (size_t)FRAME_BYTES << ring_log2;
	pool->rx = dmam_alloc_coherent(dev, pool->ring_bytes, &pool->rx_dma, GFP_KERNEL);
	pool->tx = dmam_alloc_coherent(dev, pool->ring_bytes, &pool->tx_dma, GFP_KERNEL);
	if (!pool->rx || !pool->tx)
		return dev_err_probe(dev, -ENOMEM, "two rings of %zu bytes\n", pool->ring_bytes);
	/* dma_alloc_coherent zeroes them: the link fetches the first frames at once */

	irq = platform_get_irq(pdev, 0);
	if (irq < 0)
		return irq;
	ret = devm_request_irq(dev, irq, fm_pool_irq, 0, "fpgamixer-pool", pool);
	if (ret)
		return dev_err_probe(dev, ret, "irq %d\n", irq);

	/* program it while disabled and idle, then enable */
	fm_pool_stop(pool);
	writel(lower_32_bits(pool->rx_dma), pool->ctl + CTL_RX_BASE_LO);
	writel(upper_32_bits(pool->rx_dma), pool->ctl + CTL_RX_BASE_HI);
	writel(lower_32_bits(pool->tx_dma), pool->ctl + CTL_TX_BASE_LO);
	writel(upper_32_bits(pool->tx_dma), pool->ctl + CTL_TX_BASE_HI);
	writel(ring_log2, pool->ctl + CTL_RING_LOG2);
	writel(irq_period, pool->ctl + CTL_IRQ_PERIOD);
	wmb();
	writel(1, pool->ctl + CTL_ENABLE);

	pool->misc.minor = MISC_DYNAMIC_MINOR;
	pool->misc.name = "fpgamixer-pool";
	pool->misc.fops = &fm_pool_fops;
	pool->misc.mode = 0660;
	pool->misc.parent = dev;
	ret = misc_register(&pool->misc);
	if (ret) {
		fm_pool_stop(pool);
		return dev_err_probe(dev, ret, "misc device\n");
	}
	platform_set_drvdata(pdev, pool);
	dev_info(dev, "%u ports, rings of %u frames at %pad / %pad, irq every %u frames\n",
		 pool->ports, 1u << ring_log2, &pool->rx_dma, &pool->tx_dma, irq_period);
	return 0;
}

static void fm_pool_remove(struct platform_device *pdev)
{
	struct fm_pool *pool = platform_get_drvdata(pdev);

	misc_deregister(&pool->misc);
	/* before devm frees the rings: no AXI access to them afterwards */
	fm_pool_stop(pool);
}

static const struct of_device_id fm_pool_of_match[] = {
	{ .compatible = "fpgamixer,pcm-pool" },
	{ }
};
MODULE_DEVICE_TABLE(of, fm_pool_of_match);

static struct platform_driver fm_pool_driver = {
	.probe  = fm_pool_probe,
	.remove = fm_pool_remove,
	.driver = {
		.name           = "fpgamixer-pool",
		.of_match_table = fm_pool_of_match,
	},
};
module_platform_driver(fm_pool_driver);

MODULE_DESCRIPTION("FPGAmixer port pool: the rings between the PL's pcm_pool_link and the bridges");
MODULE_LICENSE("GPL");
