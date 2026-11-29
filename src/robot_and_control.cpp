#include "robot_and_control.h"
#include "key_set.h"       // 手柄摇杆对象在本层注入，工具类不直接引用全局
#include "communication.h" // CMD_ITEM

// PC 下发过任务（底盘 turn/move/goto、升降杆 lift_to）即置位，不清零：
// 掉线 failsafe 据此把两者一起收掉。开环命令不建任务、不置标记（见头文件）。
bool pc_took_control = false;

// 新车（feature/small_car）端口表：左右各 3 台
static vex::motor left_chassis_1(vex::PORT1, vex::ratio6_1, true);
static vex::motor left_chassis_2(vex::PORT2, vex::ratio6_1, false);
static vex::motor left_chassis_3(vex::PORT3, vex::ratio6_1, true);
static vex::motor right_chassis_1(vex::PORT5, vex::ratio6_1, false);
static vex::motor right_chassis_2(vex::PORT6, vex::ratio6_1, true);
static vex::motor right_chassis_3(vex::PORT7, vex::ratio6_1, false);

static const Vec2f left_kf_table[] = {
    {-100.0f, -11.1324f},
    {-75.0f, -8.2356f},
    {-50.0f, -5.2836f},
    {-25.0f, -2.4288f},
    {-10.0f, -0.8280f},
    {0.0f, 0.0f},
    {10.0f, 0.8280f},
    {25.0f, 2.4288f},
    {50.0f, 5.2836f},
    {75.0f, 8.2356f},
    {100.0f, 11.1324f},
};
static const Vec2f right_kf_table[] = {
    {-100.0f, -10.9128f},
    {-75.0f, -7.9800f},
    {-50.0f, -5.2056f},
    {-25.0f, -2.3856f},
    {-10.0f, -0.7128f},
    {0.0f, 0.0f},
    {10.0f, 0.7128f},
    {25.0f, 2.3856f},
    {50.0f, 5.2056f},
    {75.0f, 7.9800f},
    {100.0f, 10.9128f},
};
// 逐台电机的个体属性：factor/max/min
MyMotor left_motor_list[3] = {
    {&left_chassis_1, 0.9330f, 0.597f},
    {&left_chassis_2, 1.0000f, 0.406f},
    {&left_chassis_3, 0.9240f, 0.491f},
};
MyMotor right_motor_list[3] = {
    {&right_chassis_1, 1.0000f, 0.542f},
    {&right_chassis_2, 0.9720f, 0.436f},
    {&right_chassis_3, 0.9950f, 0.516f},
};

ChassisMotorGroup left_motors(
    left_motor_list, 3,
    left_kf_table, sizeof(left_kf_table) / sizeof(left_kf_table[0]),
    0.0f, 0.0f, 0.0f);
ChassisMotorGroup right_motors(
    right_motor_list, 3,
    right_kf_table, sizeof(right_kf_table) / sizeof(right_kf_table[0]),
    0.0f, 0.0f, 0.0f);

// 定位轮端口与转向取
static vex::rotation forward_tracking_sensor(vex::PORT4, false);
static vex::rotation left_tracking_sensor(vex::PORT8, false);
// 陀螺仪；里程计按右转为正计算
static vex::inertial inertial_sensor(vex::PORT11, vex::turnType::right);

// 左右两组机械上非耦合（靠地面/车体协调）。两侧的横向协调（指令缩回、
// 电压限幅）在 Chassis 内部做——它是唯一同时看得到两侧的地方。
Chassis chassis(left_motors, right_motors,
                forward_tracking_sensor, left_tracking_sensor,
                inertial_sensor);

// 红电机 36:1（100rpm）：编码器 1800 raw/rev，位置单位一律 raw
static vex::motor lift_motor_1(vex::PORT17, vex::ratio36_1, true);
static vex::motor lift_motor_2(vex::PORT18, vex::ratio36_1, false);
static vex::motor lift_motor_3(vex::PORT19, vex::ratio36_1, false);
static vex::motor lift_motor_4(vex::PORT20, vex::ratio36_1, true);

// 前馈表先不配（kf_at / bias_at 支持"没表 = 恒 0"）。实测后按下面口径补两张表：
//   速度前馈：x = 带符号目标速度 pct，y = 稳态前馈 V（表要覆盖负半轴）
//   重力前馈：x = 位置 raw，y = 该高度悬停所需补充电压 V（四连杆力矩臂随角度变，按高度插值）

// 逐台属性：factor/volt_min 待扫压标定（cmd 开环电压就是用来测这两个的）
MyMotor lift_motor_list[4] = {
    {&lift_motor_1, 1.0f, 0.5f},
    {&lift_motor_2, 1.0f, 0.5f},
    {&lift_motor_3, 1.0f, 0.5f},
    {&lift_motor_4, 1.0f, 0.5f},
};

// 速度环 kp/ki/kd 是 V 量纲（V/pct、V/(pct·s)、V·s/pct），初值待整定；
// 位置环 kp/ki/kd 是 raw → pct，同样待整定。均可由调参表/上位机改。
LiftBar lift_bar(lift_motor_list, 4,
                           nullptr, 0, // 速度前馈表（不配 = 恒 0）
                           nullptr, 0, // 重力前馈表（不配 = 恒 0）
                           0.05f, 0.02f, 0.0f,  // 速度环：V 量纲
                           0.02f, 0.0f, 0.0f);  // 位置环：误差 raw → 输出 pct

// 整机动作实例：底盘与升降杆均构造时注入；主循环与命令表只认 robot_action
RobotAction robot_action(chassis, lift_bar, &left_axis.now_y, &left_axis.now_x);

void robot_init()
{
    left_motors.static_deadzone = 1.01f;
    left_motors.dynamic_deadzone = 0.8f;
    right_motors.static_deadzone = 1.04f;
    right_motors.dynamic_deadzone = 0.8f;
    // 升降杆摩擦垫底：重力大、摩擦小，启动电压待扫压实测（cmd 升降杆电压测出来再填）
    lift_bar.static_deadzone = 0.8f;
    lift_bar.dynamic_deadzone = 0.5f;
    // lift_bar.init() 不在这：随 RobotAction::init() 走动作层生命周期
}
