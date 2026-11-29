#include "columns_and_comm.h"
#include "robot_and_control.h"
#include "key_set.h"

// ==================== 调参表 ====================
const struct MENU_ITEM menu_item[] =
{
    // ========== 速度环（左右）==========
    {"L_kp", type_float, &left_motors.kp, "左kp", ""},
    {"L_ki", type_float, &left_motors.ki, "左ki", ""},
    {"L_kd", type_float, &left_motors.kd, "左kd", ""},
    {"R_kp", type_float, &right_motors.kp, "右kp", ""},
    {"R_ki", type_float, &right_motors.ki, "右ki", ""},
    {"R_kd", type_float, &right_motors.kd, "右kd", ""},

    {"L_st_dz", type_float, &left_motors.static_deadzone, "左静摩擦", "V"},
    {"L_dy_dz", type_float, &left_motors.dynamic_deadzone, "左动摩擦", "V"},
    {"R_st_dz", type_float, &right_motors.static_deadzone, "右静摩擦", "V"},
    {"R_dy_dz", type_float, &right_motors.dynamic_deadzone, "右动摩擦", "V"},

    // ========== 电压映射（速度环归一输出 → 三路实际电压）==========
    {"L_vmin0", type_float, &left_motor_list[0].volt_min, "左0最小电压", "V"},
    {"L_vmin1", type_float, &left_motor_list[1].volt_min, "左1最小电压", "V"},
    {"L_vmin2", type_float, &left_motor_list[2].volt_min, "左2最小电压", "V"},
    {"R_vmin0", type_float, &right_motor_list[0].volt_min, "右0最小电压", "V"},
    {"R_vmin1", type_float, &right_motor_list[1].volt_min, "右1最小电压", "V"},
    {"R_vmin2", type_float, &right_motor_list[2].volt_min, "右2最小电压", "V"},
    {"L_vf0", type_float, &left_motor_list[0].volt_factor, "左0电压系数", ""},
    {"L_vf1", type_float, &left_motor_list[1].volt_factor, "左1电压系数", ""},
    {"L_vf2", type_float, &left_motor_list[2].volt_factor, "左2电压系数", ""},
    {"R_vf0", type_float, &right_motor_list[0].volt_factor, "右0电压系数", ""},
    {"R_vf1", type_float, &right_motor_list[1].volt_factor, "右1电压系数", ""},
    {"R_vf2", type_float, &right_motor_list[2].volt_factor, "右2电压系数", ""},
    {"L_odz", type_float, &left_motors.target_deadzone, "左速度死区", "pct"},
    {"R_odz", type_float, &right_motors.target_deadzone, "右速度死区", "pct"},
    // 绑的是标定值 slow/fast（slew_rise/slew_fall 是每拍被状态覆盖的生效值，
    // 绑那里等于调了立刻被盖掉）。常规态下 slow=升压上限、fast=撤压上限。
    {"L_slewB", type_float, &left_motors.slew_slow, "左升压斜率", "V/s"},
    {"R_slewB", type_float, &right_motors.slew_slow, "右升压斜率", "V/s"},
    {"L_slewR", type_float, &left_motors.slew_fast, "左撤压斜率", "V/s"},
    {"R_slewR", type_float, &right_motors.slew_fast, "右撤压斜率", "V/s"},
    {"L_jump", type_float, &left_motors.target_jump_abs, "左大跳阈值", "pct"},
    {"R_jump", type_float, &right_motors.target_jump_abs, "右大跳阈值", "pct"},
    {"L_errI", type_float, &left_motors.error_for_i, "左I误差阈值", "pct"},
    {"R_errI", type_float, &right_motors.error_for_i, "右I误差阈值", "pct"},
    {"L_recA", type_float, &left_motors.recover_accel, "左反常加速度", "pct/s"},
    {"R_recA", type_float, &right_motors.recover_accel, "右反常加速度", "pct/s"},

    // ========== 升降杆（lift_bar：位置环 → 速度环级联 + 四态机）==========
    {"lift_pkp", type_float, &lift_bar.pos_pid.kp, "升位置kp", "pct/raw"},
    {"lift_pki", type_float, &lift_bar.pos_pid.ki, "升位置ki", "pct/(raw*s)"},
    {"lift_pkd", type_float, &lift_bar.pos_pid.kd, "升位置kd", ""},
    {"lift_vkp", type_float, &lift_bar.kp, "升速度kp", "V/pct"},
    {"lift_vki", type_float, &lift_bar.ki, "升速度ki", "V/(pct*s)"},
    {"lift_vkd", type_float, &lift_bar.kd, "升速度kd", ""},
    {"lift_sdz", type_float, &lift_bar.static_deadzone, "升静摩擦垫", "V"},
    {"lift_ddz", type_float, &lift_bar.dynamic_deadzone, "升动摩擦垫", "V"},
    {"lift_smax", type_float, &lift_bar.max_speed, "升可达满速", "pct"},
    {"lift_tol", type_float, &lift_bar.tol_raw, "升到位容差", "raw"},
    {"lift_tolo", type_float, &lift_bar.tol_out_raw, "升退出容差", "raw"},
    {"lift_jump", type_float, &lift_bar.jump_raw, "升大跳阈值", "raw"},
    {"lift_lim0", type_float, &lift_bar.lim_min, "升行程下端", "raw"},
    {"lift_lim1", type_float, &lift_bar.lim_max, "升行程上端", "raw"},
    {"lift_stspd", type_float, &lift_bar.stop_speed, "升回落速度", "pct"},
    {"lift_step", type_float, &lift_bar.stop_eps, "升到底判据", "raw"},

    // 升降杆逐台属性：vf=出力均摊标定，vmax=结构限幅（别搞坏的安全闸），vmin=死区
    {"lift_vf0", type_float, &lift_motor_list[0].volt_factor, "升0电压系数", ""},
    {"lift_vf1", type_float, &lift_motor_list[1].volt_factor, "升1电压系数", ""},
    {"lift_vf2", type_float, &lift_motor_list[2].volt_factor, "升2电压系数", ""},
    {"lift_vf3", type_float, &lift_motor_list[3].volt_factor, "升3电压系数", ""},
    {"lift_vmin0", type_float, &lift_motor_list[0].volt_min, "升0最小电压", "V"},
    {"lift_vmin1", type_float, &lift_motor_list[1].volt_min, "升1最小电压", "V"},
    {"lift_vmin2", type_float, &lift_motor_list[2].volt_min, "升2最小电压", "V"},
    {"lift_vmin3", type_float, &lift_motor_list[3].volt_min, "升3最小电压", "V"},

    // 手柄松杆减速缓冲
    {"man_decay", type_uint32_t, &robot_action.manual_stop_delay, "松杆停车延迟", "us"},
    // 45° 倾角时的转弯半径(m)：方向定半径，与杆量无关
    {"turn_r45", type_float, &robot_action.turn_radius_45, "45度转弯半径", "m"},

    // // ========== 位置环 ==========
    // {"d_kp", type_float, &robot_action.distance_pid.kp, "距离kp", ""},
    // {"d_ki", type_float, &robot_action.distance_pid.ki, "距离ki", ""},
    // {"d_kd", type_float, &robot_action.distance_pid.kd, "距离kd", ""},
    // {"d_max", type_float, &robot_action.distance_pid.max_output, "距离环限速", "pct"},

    // {"h_kp", type_float, &robot_action.heading_pid.kp, "纠偏kp", ""},
    // {"h_ki", type_float, &robot_action.heading_pid.ki, "纠偏ki", ""},
    // {"h_kd", type_float, &robot_action.heading_pid.kd, "纠偏kd", ""},
    // {"h_max", type_float, &robot_action.heading_pid.max_output, "纠偏限速", "pct"},

    // {"t_kp", type_float, &robot_action.turn_pid.kp, "转向kp", ""},
    // {"t_ki", type_float, &robot_action.turn_pid.ki, "转向ki", ""},
    // {"t_kd", type_float, &robot_action.turn_pid.kd, "转向kd", ""},
    // {"t_max", type_float, &robot_action.turn_pid.max_output, "转向限速", "pct"},

    // // ========== 满速 / 容差 ==========
    // {"L_max", type_float, &left_motors.max_speed, "左满速", "pct"},
    // {"R_max", type_float, &right_motors.max_speed, "右满速", "pct"},

    // {"dist_tol", type_float, &robot_action.distance_tolerance, "距离容差", "m"},
    // {"v_tol", type_float, &robot_action.linear_speed_tolerance, "线速度容差", "m/s"},
    // {"head_tol", type_float, &robot_action.heading_tolerance, "直线航向容差", "deg"},
    // {"ang_tol", type_float, &robot_action.angle_tolerance, "转角容差", "deg"},
    // {"w_tol", type_float, &robot_action.angular_speed_tolerance, "角速度容差", "deg/s"},
    // {"man_dz", type_int32_t, &robot_action.manual_deadzone, "摇杆死区", ""},
};

const uint8_t menu_item_count = sizeof(menu_item) / sizeof(menu_item[0]);

// ==================== 监控表 ====================
// 监控表要在运行时被通信模块改订阅档位（改tag字段），不能加const。
MENU_ITEM monitor_menu_item[] =
{
    // 场地图语义：订阅+高速+KIND
    {"chassis_x", type_float, &chassis.x, "全局X", "m", monitor_tag_pos_x},
    {"chassis_y", type_float, &chassis.y, "全局Y", "m", monitor_tag_pos_y},
    {"chassis_heading", type_float, &chassis.heading, "航向", "deg", monitor_tag_yaw},

    // 本段相对量
    {"dist_seg", type_float, &chassis.distance_from_reset, "段内前向", "m", monitor_tag_fast},
    {"side_seg", type_float, &chassis.side_distance_from_reset, "段内侧向", "m", monitor_tag_fast},
    {"head_seg", type_float, &chassis.heading_from_reset, "段内转角", "deg", monitor_tag_fast},

    // 瞬时速度
    {"v_lin", type_float, &chassis.linear_speed, "线速度", "m/s", monitor_tag_fast},
    {"w_ang", type_float, &chassis.angular_speed, "角速度", "deg/s", monitor_tag_fast},

    // 定位轮原始累计
    {"trk_fwd", type_float, &chassis.forward_tracking_distance, "前向轮里程", "m", monitor_tag_slow},
    {"trk_side", type_float, &chassis.side_tracking_distance, "侧向轮里程", "m", monitor_tag_slow},

    // 指令电压
    {"L0_Vcmd", type_float, &left_motor_list[0].volt_output, "左0指令电压", "V", monitor_tag_fast},
    {"R0_Vcmd", type_float, &right_motor_list[0].volt_output, "右0指令电压", "V", monitor_tag_fast},
    {"L1_Vcmd", type_float, &left_motor_list[1].volt_output, "左1指令电压", "V", monitor_tag_slow},
    {"R1_Vcmd", type_float, &right_motor_list[1].volt_output, "右1指令电压", "V", monitor_tag_slow},
    {"L2_Vcmd", type_float, &left_motor_list[2].volt_output, "左2指令电压", "V", monitor_tag_slow},
    {"R2_Vcmd", type_float, &right_motor_list[2].volt_output, "右2指令电压", "V", monitor_tag_slow},

    // 指令转速（速度环目标）
    {"L_tgt", type_float, &left_motors.target, "左指令转速", "pct", monitor_tag_fast},
    {"R_tgt", type_float, &right_motors.target, "右指令转速", "pct", monitor_tag_fast},
    {"L_integral", type_float, &left_motors.integral, "左PID积分", "", monitor_tag_fast},
    {"R_integral", type_float, &right_motors.integral, "右PID积分", "", monitor_tag_fast},
    // 本拍前馈输出
    {"L_ff", type_float, &left_motors.feedforward, "左前馈", "", monitor_tag_fast},
    {"R_ff", type_float, &right_motors.feedforward, "右前馈", "", monitor_tag_fast},
    {"L_error", type_float, &left_motors.error, "左PID误差", "", monitor_tag_fast},
    {"R_error", type_float, &right_motors.error, "右PID误差", "", monitor_tag_fast},
    // 速度环状态机：0=Stopped 1=Transit 2=Track 3=Stable 4=Recover 5=Stall
    {"L_state", type_spin_state, &left_motors.spin_state, "左环状态", "", monitor_tag_fast},
    {"R_state", type_spin_state, &right_motors.spin_state, "右环状态", "", monitor_tag_fast},

    // 转速/加速度（speed 环内部量，慢1拍）
    {"L_pct", type_float, &left_motors.pre_v, "左转速(慢1拍)", "pct", monitor_tag_fast},
    {"R_pct", type_float, &right_motors.pre_v, "右转速(慢1拍)", "pct", monitor_tag_fast},
    {"L_a", type_float, &left_motors.pre_a, "左加速度(慢1拍)", "pct", monitor_tag_fast},
    {"R_a", type_float, &right_motors.pre_a, "右加速度(慢1拍)", "pct", monitor_tag_fast},

    // 实际电压：SDK 回读
    {"L0_Vact", [] { return static_cast<float>(left_motors.motors[0].motor->voltage(vex::voltageUnits::volt)); }, "左0实际电压", "V", monitor_tag_fast},
    {"R0_Vact", [] { return static_cast<float>(right_motors.motors[0].motor->voltage(vex::voltageUnits::volt)); }, "右0实际电压", "V", monitor_tag_fast},
    {"L1_Vact", [] { return static_cast<float>(left_motors.motors[1].motor->voltage(vex::voltageUnits::volt)); }, "左1实际电压", "V", monitor_tag_slow},
    {"R1_Vact", [] { return static_cast<float>(right_motors.motors[1].motor->voltage(vex::voltageUnits::volt)); }, "右1实际电压", "V", monitor_tag_slow},
    {"L2_Vact", [] { return static_cast<float>(left_motors.motors[2].motor->voltage(vex::voltageUnits::volt)); }, "左2实际电压", "V", monitor_tag_slow},
    {"R2_Vact", [] { return static_cast<float>(right_motors.motors[2].motor->voltage(vex::voltageUnits::volt)); }, "右2实际电压", "V", monitor_tag_slow},

    {"L0_I", [] { return static_cast<float>(left_motors.motors[0].motor->current(vex::currentUnits::amp)); }, "左0电流", "A", monitor_tag_slow},
    {"L0_pct", [] { return static_cast<float>(left_motors.motors[0].motor->velocity(vex::velocityUnits::pct)); }, "左0转速", "pct", monitor_tag_slow},
    {"L1_I", [] { return static_cast<float>(left_motors.motors[1].motor->current(vex::currentUnits::amp)); }, "左1电流", "A", monitor_tag_slow},
    {"L1_pct", [] { return static_cast<float>(left_motors.motors[1].motor->velocity(vex::velocityUnits::pct)); }, "左1转速", "pct", monitor_tag_slow},
    {"L2_I", [] { return static_cast<float>(left_motors.motors[2].motor->current(vex::currentUnits::amp)); }, "左2电流", "A", monitor_tag_slow},
    {"L2_pct", [] { return static_cast<float>(left_motors.motors[2].motor->velocity(vex::velocityUnits::pct)); }, "左2转速", "pct", monitor_tag_slow},

    {"R0_I", [] { return static_cast<float>(right_motors.motors[0].motor->current(vex::currentUnits::amp)); }, "右0电流", "A", monitor_tag_slow},
    {"R0_pct", [] { return static_cast<float>(right_motors.motors[0].motor->velocity(vex::velocityUnits::pct)); }, "右0转速", "pct", monitor_tag_slow},
    {"R1_I", [] { return static_cast<float>(right_motors.motors[1].motor->current(vex::currentUnits::amp)); }, "右1电流", "A", monitor_tag_slow},
    {"R1_pct", [] { return static_cast<float>(right_motors.motors[1].motor->velocity(vex::velocityUnits::pct)); }, "右1转速", "pct", monitor_tag_slow},
    {"R2_I", [] { return static_cast<float>(right_motors.motors[2].motor->current(vex::currentUnits::amp)); }, "右2电流", "A", monitor_tag_slow},
    {"R2_pct", [] { return static_cast<float>(right_motors.motors[2].motor->velocity(vex::velocityUnits::pct)); }, "右2转速", "pct", monitor_tag_slow},

    // 升降杆（lift_bar）：state 0=Stoped 1=Lift 2=Hold 3=Stoping
    {"lift_state", type_uint8_t, &lift_bar.state, "升状态", "", monitor_tag_fast},
    {"lift_pos", type_float, &lift_bar.position, "升位置", "raw", monitor_tag_fast},
    {"lift_tgt", type_float, &lift_bar.pos_target, "升目标位置", "raw", monitor_tag_fast},
    {"lift_err", type_float, &lift_bar.pos_error, "升位置误差", "raw", monitor_tag_fast},
    {"lift_vtgt", type_float, &lift_bar.target, "升速度目标", "pct", monitor_tag_fast},
    {"lift_spd", type_float, &lift_bar.now_v, "升速度", "pct", monitor_tag_fast},
    {"lift_out", type_float, &lift_bar.output_raw, "升请求电压", "V", monitor_tag_fast},
    {"lift_vapp", type_float, &lift_bar.output_applied, "升下发电压", "V", monitor_tag_fast},
    {"lift_bias", type_float, &lift_bar.gravity_bias, "升重力前馈", "V", monitor_tag_fast},
    {"lift_I", [] { return static_cast<float>(lift_bar.motors[0].motor->current(vex::currentUnits::amp)); }, "升电流", "A", monitor_tag_fast},
    {"lift_arr", [] { return lift_bar.arrived ? 1.0f : 0.0f; }, "升到位", "", monitor_tag_slow},

    // 逐台：验转向同号、验齿轮都啮上（某台空转时它这几项会明显离群）
    {"lift_m0_pos", [] { return static_cast<float>(lift_bar.motors[0].motor->position(vex::rotationUnits::raw)); }, "升0位置", "raw", monitor_tag_slow},
    {"lift_m1_pos", [] { return static_cast<float>(lift_bar.motors[1].motor->position(vex::rotationUnits::raw)); }, "升1位置", "raw", monitor_tag_slow},
    {"lift_m2_pos", [] { return static_cast<float>(lift_bar.motors[2].motor->position(vex::rotationUnits::raw)); }, "升2位置", "raw", monitor_tag_slow},
    {"lift_m3_pos", [] { return static_cast<float>(lift_bar.motors[3].motor->position(vex::rotationUnits::raw)); }, "升3位置", "raw", monitor_tag_slow},
    {"lift_m0_I", [] { return static_cast<float>(lift_bar.motors[0].motor->current(vex::currentUnits::amp)); }, "升0电流", "A", monitor_tag_slow},
    {"lift_m1_I", [] { return static_cast<float>(lift_bar.motors[1].motor->current(vex::currentUnits::amp)); }, "升1电流", "A", monitor_tag_slow},
    {"lift_m2_I", [] { return static_cast<float>(lift_bar.motors[2].motor->current(vex::currentUnits::amp)); }, "升2电流", "A", monitor_tag_slow},
    {"lift_m3_I", [] { return static_cast<float>(lift_bar.motors[3].motor->current(vex::currentUnits::amp)); }, "升3电流", "A", monitor_tag_slow},
    {"lift_m0_Vcmd", type_float, &lift_motor_list[0].volt_output, "升0指令电压", "V", monitor_tag_slow},
    {"lift_m1_Vcmd", type_float, &lift_motor_list[1].volt_output, "升1指令电压", "V", monitor_tag_slow},
    {"lift_m2_Vcmd", type_float, &lift_motor_list[2].volt_output, "升2指令电压", "V", monitor_tag_slow},
    {"lift_m3_Vcmd", type_float, &lift_motor_list[3].volt_output, "升3指令电压", "V", monitor_tag_slow},

    // 实际电压：SDK 回读
    {"lift_m0_Vact", [] { return static_cast<float>(lift_bar.motors[0].motor->voltage(vex::voltageUnits::volt)); }, "升0实际电压", "V", monitor_tag_slow},
    {"lift_m1_Vact", [] { return static_cast<float>(lift_bar.motors[1].motor->voltage(vex::voltageUnits::volt)); }, "升1实际电压", "V", monitor_tag_slow},
    {"lift_m2_Vact", [] { return static_cast<float>(lift_bar.motors[2].motor->voltage(vex::voltageUnits::volt)); }, "升2实际电压", "V", monitor_tag_slow},
    {"lift_m3_Vact", [] { return static_cast<float>(lift_bar.motors[3].motor->voltage(vex::voltageUnits::volt)); }, "升3实际电压", "V", monitor_tag_slow},

    // 手柄摇杆原始值
    {"axis_Lx", type_int32_t, &left_axis.now_x, "左杆X", nullptr, monitor_tag_slow},
    {"axis_Ly", type_int32_t, &left_axis.now_y, "左杆Y", nullptr, monitor_tag_slow},
    {"axis_Rx", type_int32_t, &right_axis.now_x, "右杆X", nullptr, monitor_tag_slow},
    {"axis_Ry", type_int32_t, &right_axis.now_y, "右杆Y", nullptr, monitor_tag_slow},
    {"battery", [] { return static_cast<float>(Brain.Battery.capacity()); }, "电池电量", "%", monitor_tag_slow},
};

const uint8_t monitor_menu_item_count = sizeof(monitor_menu_item) / sizeof(monitor_menu_item[0]);

// ==================== 动作命令表 ====================
static uint8_t cmd_stop(const uint8_t *p)
{
    (void)p;                       // 无参：只停底盘
    robot_action.stop_move(50000); // 底盘缓停：0V 减速 → 近零 / 到时硬刹
    return USB_Comm::ok;
}

static uint8_t cmd_turn(const uint8_t *p)
{
    pc_took_control = true; // PC 位置环任务：掉线 failsafe 在 is_busy 时据此收车
    if (robot_action.is_busy())
        return USB_Comm::busy;
    float angle;
    memcpy(&angle, p, sizeof(angle));
    robot_action.turn(angle);
    return USB_Comm::ok;
}

static uint8_t cmd_move(const uint8_t *p)
{
    pc_took_control = true;
    if (robot_action.is_busy())
        return USB_Comm::busy;
    float distance;
    memcpy(&distance, p, sizeof(distance));
    robot_action.move(distance);
    return USB_Comm::ok;
}

static uint8_t cmd_goto(const uint8_t *p)
{
    pc_took_control = true;
    if (robot_action.is_busy())
        return USB_Comm::busy;
    float arg[3]; // x前(米)、y右(米)、heading最终朝向(度)，紧凑小端排列
    memcpy(arg, p, sizeof(arg));
    robot_action.goto_local(arg[0], arg[1], arg[2]);
    return USB_Comm::ok;
}

static MotorGroup *const raw_groups[] = {&left_motors, &right_motors};
static const uint8_t raw_group_count = sizeof(raw_groups) / sizeof(raw_groups[0]);

static uint8_t cmd_group_volt(const uint8_t *p)
{
    if (robot_action.is_busy())
        return USB_Comm::busy;
    uint8_t group;
    float volt[4];
    memcpy(&group, p, sizeof(group));
    memcpy(volt, p + sizeof(group), sizeof(volt));
    if (group >= raw_group_count)
        return USB_Comm::reject;
    raw_groups[group]->set_volt(volt);
    return USB_Comm::ok;
}

static uint8_t cmd_set_spin(const uint8_t *p)
{
    if (robot_action.is_busy())
        return USB_Comm::busy;
    float arg[2];
    memcpy(arg, p, sizeof(arg));
    chassis.output(arg[0], arg[1]);
    return USB_Comm::ok;
}

static uint8_t cmd_reset_pos(const uint8_t *p)
{
    float arg[3];
    memcpy(arg, p, sizeof(arg));
    chassis.x = arg[0];
    chassis.y = arg[1];
    chassis.heading_offset = arg[2] - chassis.imu_heading;
    chassis.heading = arg[2]; // 同步供 begin_segment() 快照
    chassis.begin_segment();
    return USB_Comm::ok;
}

static uint8_t cmd_lift_to(const uint8_t *p)
{
    float raw; // 目标位置（编码器 raw；ratio36_1 下 1 rev = 1800 raw）
    memcpy(&raw, p, sizeof(raw));
    pc_took_control = true;   // 与底盘共用：掉线时两者一起收
    lift_bar.lift_to(raw);    // 单机构命令直接给电机组，不经 RobotAction 转发
    return USB_Comm::ok;
}

static uint8_t cmd_lift_volt(const uint8_t *p)
{
    float volt[4]; // 逐台电压（V），直通下发；顺序同 lift_motor_list（升0~3）
    memcpy(volt, p, sizeof(volt));
    lift_bar.set_volt(volt);
    return USB_Comm::ok;
}

static uint8_t cmd_stop_upper(const uint8_t *p)
{
    (void)p;          // 无参
    lift_bar.stop();  // 受控回落，到底才断电；pc_took_control 是历史标记，不清零
    return USB_Comm::ok;
}

static const VALUE_TYPE cmd_f_type[] = {type_float};
static const VALUE_TYPE cmd_2f_type[] = {type_float, type_float};
static const VALUE_TYPE cmd_3f_type[] = {type_float, type_float, type_float};
static const VALUE_TYPE cmd_4f_type[] = {type_float, type_float, type_float, type_float};
static const VALUE_TYPE cmd_ui8_4f_type[] = {type_uint8_t, type_float, type_float, type_float, type_float};

static const struct __attribute__((packed))
{
    uint8_t group_min, group_max;
    float v0_min, v0_max, v1_min, v1_max, v2_min, v2_max, v3_min, v3_max;
} range_group_volt = {0, 1, -12.0f, 12.0f, -12.0f, 12.0f, -12.0f, 12.0f, -12.0f, 12.0f};

// 本车动作命令总表，非 static 供外部链接
const CMD_ITEM robot_cmds[] = {
    {cmd_stop, nullptr, nullptr, 0, "停止底盘", CMD_ITEM::stop, nullptr},
    {cmd_turn, cmd_f_type, (const char *[]) { "角度(度)" }, 1, "原地转向", CMD_ITEM::normal, nullptr},
    {cmd_move, cmd_f_type, (const char *[]) { "距离(米)" }, 1, "直行", CMD_ITEM::normal, (const void *)&(const float[2]) { -5.0f, 5.0f }},
    {cmd_goto, cmd_3f_type, (const char *[]) { "x前(米)", "y右(米)", "航向(度)" }, 3, "局部移动", CMD_ITEM::normal, (const void *)&(const float[6]) { -3.6f, 3.6f, -3.6f, 3.6f, -360.0f, 360.0f }},
    {cmd_group_volt, cmd_ui8_4f_type, (const char *[]) { "组别(0左1右)", "0号电压", "1号电压", "2号电压", "3号电压" }, 5, "组开环电压", CMD_ITEM::normal, &range_group_volt},
    {cmd_set_spin, cmd_2f_type, (const char *[]) { "左目标速度", "右目标速度" }, 2, "设置底盘目标速度", CMD_ITEM::normal, (const void *)&(const float[4]) { -100.0f, 100.0f, -100.0f, 100.0f }},
    {cmd_reset_pos, cmd_3f_type, (const char *[]) { "坐标x", "坐标y", "航向yaw" }, 3, "重置底盘位置", CMD_ITEM::normal, nullptr},
    {cmd_lift_to, cmd_f_type, (const char *[]) { "目标位置(raw)" }, 1, "升降杆位置", CMD_ITEM::normal, (const void *)&(const float[2]) { 0.0f, 5400.0f }},
    {cmd_lift_volt, cmd_4f_type, (const char *[]) { "升0电压", "升1电压", "升2电压", "升3电压" }, 4, "升降杆电压", CMD_ITEM::normal, (const void *)&(const float[8]) { -12.0f, 12.0f, -12.0f, 12.0f, -12.0f, 12.0f, -12.0f, 12.0f }},
    {cmd_stop_upper, nullptr, nullptr, 0, "停止升降杆", CMD_ITEM::stop, nullptr},
};
// ==================== 按键表 ====================
KEY_ITEM key_table[] = {
    {"遥控开关", PRESS(key_remote), RELEASE(key_remote), false},
};

// ==================== 枚举码表 ====================
// 标签表
static const char *const spin_state_label[] = {"停车", "起步", "跟踪", "稳定", "外扰", "顶死"};
// 枚举总表：哨兵 type_enum_last(0xDF) 专存类型名，index=type_id-0xA0
static const char *const enum_type_name_table[] = {"spin_state"};

// ==================== 目录表清单 ====================
#define COLUMN(id, col) {id, (uint8_t)(sizeof(col) / sizeof(col[0])), col}

// 实际存在哪几张表就写几行，顺序随意；缺表就不写。id 是上行目录帧命令字/枚举 type_id
USB_Comm::Column column_table[] = {
    COLUMN(USB_Comm::Tun, menu_item),
    COLUMN(USB_Comm::Mon, monitor_menu_item),
    COLUMN(USB_Comm::Cmd, robot_cmds),
    COLUMN(USB_Comm::Name, key_table),
    COLUMN(type_spin_state, spin_state_label), // 枚举码表：id=type_id，src=标签表
    COLUMN(type_enum_last, enum_type_name_table), // 枚举总表：index=type_id-0xA0，值=类型名
};

// 上位机通信端点：表清单整块传进去，类里不再按表类型各存一份指针
USB_Comm comm(column_table, sizeof(column_table) / sizeof(column_table[0]));
