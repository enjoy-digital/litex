#include <irq.h>

#include <system.h>
#include <generated/mem.h>
#include <generated/csr.h>

/* Regions behind a L2 cache, main_ram when not described by the SoC. */
#if defined(CONFIG_L2_SIZE) && !defined(L2_CACHES) && defined(MAIN_RAM_BASE_VA)
#define L2_CACHES(f) f(MAIN_RAM_BASE_VA, CONFIG_L2_SIZE)
#endif

void flush_l2_cache(void)
{
#ifdef L2_CACHES
	unsigned int i;
#define FLUSH_L2_CACHE(base, size) \
	for(i=0;i<2*(size)/4;i++) { \
		((volatile unsigned int *) (base))[i]; \
	}
	L2_CACHES(FLUSH_L2_CACHE)
#undef FLUSH_L2_CACHE
#endif
}

void busy_wait(unsigned int ms)
{
	timer0_en_write(0);
	timer0_reload_write(0);
	timer0_load_write(CONFIG_CLOCK_FREQUENCY/1000*ms);
	timer0_en_write(1);
	timer0_update_value_write(1);
	while(timer0_value_read()) timer0_update_value_write(1);
}

void busy_wait_us(unsigned int us)
{
	timer0_en_write(0);
	timer0_reload_write(0);
	timer0_load_write(CONFIG_CLOCK_FREQUENCY/1000000*us);
	timer0_en_write(1);
	timer0_update_value_write(1);
	while(timer0_value_read()) timer0_update_value_write(1);
}
