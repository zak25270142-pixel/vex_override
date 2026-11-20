#ifndef __MY_MAIN_H__
#define __MY_MAIN_H__

#include "vex.h"
#include "tool.h"

constexpr float full_volt = 12.0f;

// 监控项 tag 单字节位域：bit7 订阅 / bit6 高速 / bit5 getter / bit4~3 预留 / bit2~0 语义种类。
// 位模式一律写 0b——哪位干啥一眼可见，不再给每个位或每段起常量名。
static constexpr uint8_t MENU_TAG_KIND_NONE = 0u;
static constexpr uint8_t MENU_TAG_KIND_POS_X = 1u;
static constexpr uint8_t MENU_TAG_KIND_POS_Y = 2u;
static constexpr uint8_t MENU_TAG_KIND_YAW = 3u;

// 表项常用默认 tag（组合预设，构造目录表时复用；不是位定义）
static constexpr uint8_t monitor_tag_none = 0b00000000;                         // 不订阅
static constexpr uint8_t monitor_tag_slow = 0b10000000;                         // 订阅 + 低速 + 内存指针
static constexpr uint8_t monitor_tag_fast = 0b11000000;                         // 订阅 + 高速 + 内存指针
static constexpr uint8_t monitor_tag_pos_x = 0b11000000 | MENU_TAG_KIND_POS_X;
static constexpr uint8_t monitor_tag_pos_y = 0b11000000 | MENU_TAG_KIND_POS_Y;
static constexpr uint8_t monitor_tag_yaw = 0b11000000 | MENU_TAG_KIND_YAW;

// 无参读函数：返回 float；监控项的 data_type 必须为 type_float 才能用此构造函数。
// （当前协议 GETTER 项固定发 4B float；若未来需其他类型，再按 VALUE_TYPE 追加同风格 typedef。）
typedef float (*MenuFloatGetter)();

// 菜单与通信共用的条目描述：名字、数据类型、数据指针、中文名、单位、监控标签
// data_ptr 双重含义（由 tag 的 bit5 区分）：
//   - 未置 GETTER：指向可读写变量（调参/普通监控）
//   - 已置 GETTER：值为 MenuFloatGetter，只读
struct MENU_ITEM
{
    const char *item_name;
    VALUE_TYPE data_type;
    void *data_ptr;
    const char *Chinese_name;
    const char *unit;
    uint8_t tag; // 监控表用位域；调参表保持 0 即可
    // 内存项（可读写）：ptr 为变量地址
    constexpr MENU_ITEM(const char *name, VALUE_TYPE type, void *ptr, const char *c,
                        const char *u = nullptr, uint8_t t = monitor_tag_none)
        : item_name(name), data_type(type), data_ptr(ptr), Chinese_name(c), unit(u), tag(t)
    {
    }
    // getter 只读项：固定 type_float；get 无参，返回 float；tag 自动置 bit5
    MENU_ITEM(const char *name, MenuFloatGetter get, const char *c,
              const char *u, uint8_t t)
        : item_name(name), data_type(type_float), data_ptr(reinterpret_cast<void *>(get)),
        Chinese_name(c), unit(u), tag((uint8_t)(t | 0b00100000))
    {
    }
    bool is_getter() const { return get_bit(tag, 5); }
    bool is_subscribed() const { return get_bit(tag, 7); }
    bool is_fast() const { return get_bit(tag, 6); }
};

void my_Init();
void my_while();

extern vex::brain Brain;

// menu_func.cpp
void reset_origin(int16_t x = 0, int16_t y = 0, uint16_t width = 480, uint16_t height = 272);

// timer.cpp
uint32_t get_time_ms();
uint32_t get_time_us();

#endif
