#ifndef __TOOL_H__
#define __TOOL_H__

#include "stdint.h"

enum VALUE_TYPE : uint8_t
{
    type_uint8_t = 0,
    type_uint16_t,
    type_uint32_t,
    type_uint64_t,
    type_int8_t,
    type_int16_t,
    type_int32_t,
    type_int64_t,
    type_float,
    type_double = 9,
    type_str,
    type_bool,
    type_on_off,
    type_color,
    type_other, // default

    type_enum_first = 0xA0, // 扩展枚举段起点
    type_enum_last = 0xDF,  // 段末：共 64 张
};

// 一个 type 在协议帧里占几个字节；str/other 无定长，返回 0 表示不可发。
uint8_t value_size(uint8_t type);

// 几何常量与角度换算
constexpr float math_pi = 3.1415927f;
constexpr float deg_to_rad = math_pi / 180.0f;
constexpr float rad_to_deg = 180.0f / math_pi;

// 通用二维点。
struct Vec2f
{
    float x;
    float y;
};
struct position16t
{
    int16_t x;
    int16_t y;
};
struct Size16t
{
    position16t start_p; // 标记顶点
    int16_t width;       // 标记宽
    int16_t height;      // 高
};

// 通用位操作：n 从最低位 0 起。不绑定任何协议字段，只替代手写移位与掩码。
constexpr uint8_t get_bit(uint8_t v, uint8_t n) { return (uint8_t)((v >> n) & 1u); }
constexpr uint8_t get_low(uint8_t v, uint8_t n) { return (uint8_t)(v & ((1u << n) - 1u)); }
// 两值取小：返回 a、b 中较小者。
constexpr uint8_t min_u8(uint8_t a, uint8_t b) { return a < b ? a : b; }
constexpr uint16_t min_u16(uint16_t a, uint16_t b) { return a < b ? a : b; }

void value_to_str(void *ptr, char *str_buffer, uint8_t type);
uint64_t ten_xx_num(int8_t num);

// 非对称压摆（速率限制器）：以 prev 为锚，按 rise/fall 速率把 req 收进本拍可达区间。
float slew_step(float req, float prev, float rise, float fall, float dt);

// 升序 x 的分段线性插值：target 落在 [x0,xn] 内按距离加权，越界取端点 y。
float linear_at(const Vec2f *node, uint8_t n, float target);

#endif
