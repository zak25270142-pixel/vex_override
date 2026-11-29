#ifndef __MY_MAIN_H__
#define __MY_MAIN_H__

#include "vex.h"
#include "tool.h"

constexpr float full_volt = 12.0f;

void my_Init();
void my_while();

extern vex::brain Brain;

// menu_func.cpp
void reset_origin(int16_t x = 0, int16_t y = 0, uint16_t width = 480, uint16_t height = 272);

// timer.cpp
uint32_t get_time_ms();
uint32_t get_time_us();

#endif
