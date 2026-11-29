#include "tool.h"
#include <cmath>
#include <stdio.h>
#include <string.h>

// 一个 VALUE_TYPE 在协议帧里占几个字节；str/other 无定长，返回 0 表示不可发。
uint8_t value_size(uint8_t type)
{
    if (type >= type_enum_first && type <= type_enum_last)
        return 1; // 扩展枚举段（见各表的 VALUE_TYPE_EXPAND）：存的是 label 下标
    switch (type)
    {
    case type_uint8_t:
    case type_int8_t:
    case type_bool:
    case type_on_off:
        return 1;
    case type_uint16_t:
    case type_int16_t:
        return 2;
    case type_uint32_t:
    case type_int32_t:
    case type_float:
        return 4;
    case type_uint64_t:
    case type_int64_t:
    case type_double:
        return 8;
    case type_color:
        return 3; // 颜色只传RGB三个分量
    default:
        return 0;
    }
}

void value_to_str(void *ptr, char *str_buffer, uint8_t type)
{
    if (type >= type_enum_first && type <= type_enum_last) // 扩展枚举段
    {
        snprintf(str_buffer, 25, "%u", (unsigned)*(uint8_t *)ptr); // 枚举码：屏上只给原始下标
        return;
    }
    switch (type)
    {
    case type_uint8_t:
        snprintf(str_buffer, 25, "%u", (unsigned)*(uint8_t *)ptr);
        break;
    case type_uint16_t:
        snprintf(str_buffer, 25, "%u", (unsigned)*(uint16_t *)ptr);
        break;
    case type_uint32_t:
        snprintf(str_buffer, 25, "%u", (unsigned)*(uint32_t *)ptr);
        break;
    case type_uint64_t:
        snprintf(str_buffer, 25, "%llu", *(uint64_t *)ptr);
        break;
    case type_int8_t:
        snprintf(str_buffer, 25, "%d", (int)*(int8_t *)ptr);
        break;
    case type_int16_t:
        snprintf(str_buffer, 25, "%d", (int)*(int16_t *)ptr);
        break;
    case type_int32_t:
        snprintf(str_buffer, 25, "%d", (int)*(int32_t *)ptr);
        break;
    case type_int64_t:
        snprintf(str_buffer, 25, "%lld", *(int64_t *)ptr);
        break;
    case type_float:
        snprintf(str_buffer, 25, "%.4f", *(float *)ptr);
        break;
    case type_double:
        snprintf(str_buffer, 25, "%.8f", *(double *)ptr);
        break;
    default:
        memcpy(str_buffer, "error", 6);
        break;
    }
}
uint64_t ten_xx_num(int8_t num)
{
    if (num < 0)
    {
        num = -num;
    }
    uint64_t ans = 1;
    for (; num > 0; num--)
    {
        ans *= 10;
    }
    return ans;
}

// 压摆窗口：把 req 收到"以 prev 为锚、按速率张开"的区间里，返回收好之后的值。
float slew_step(float req, float prev, float rise, float fall, float dt)
{
    if (req * prev < 0.0f) // 换向
    {
        const float t_zero = fabsf(prev) / fall; // 撤到 0 要花的时间
        if (t_zero >= dt)                        // 本拍撤不完，窗口缩成一个点
            return prev - copysignf(fall * dt, prev);
        return copysignf(fminf(fabsf(req), rise * (dt - t_zero)), req);
    }
    const float step = (fabsf(req) > fabsf(prev) ? rise : fall) * dt;
    return fminf(fmaxf(req, prev - step), prev + step);
}

// 升序 x 的分段线性插值：target 落在 [x0,xn] 内按距离加权，越界取端点 y。
float linear_at(const Vec2f *node, uint8_t n, float target)
{
    if (node == nullptr || n == 0)
        return 0.0f;
    if (target <= node[0].x)
        return node[0].y;
    for (uint8_t i = 1; i < n; i++)
    {
        if (target <= node[i].x)
        {
            const float t = (target - node[i - 1].x) / (node[i].x - node[i - 1].x);
            return node[i - 1].y + (node[i].y - node[i - 1].y) * t;
        }
    }
    return node[n - 1].y;
}
