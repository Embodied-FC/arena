function renderDevice(root, { hardware, error } = {}) {
  const node = (tag, text, className) => {
    const element = document.createElement(tag)
    if (text !== undefined) element.textContent = text
    if (className) element.className = className
    return element
  }
  const number = new Intl.NumberFormat('en-US', { maximumSignificantDigits: 6, useGrouping: false })
  const scalar = value => typeof value === 'number' ? number.format(value) : '—'
  const range = (values, unit) => values ? `${values.map(scalar).join(' 至 ')} ${unit}` : '未限位'
  const values = list => list?.length ? list.join('、') : '—'
  const clock = value => ({ simulation: '仿真时间', wall: '实际时间' }[value] ?? value)
  const rate = data => `${scalar(data.frequency_hz)} Hz · ${clock(data.clock)}`
  const list = rows => {
    const block = node('dl', undefined, 'device-kv')
    for (const [key, value] of rows) {
      const group = node('div')
      group.append(node('dt', key), node('dd', value))
      block.append(group)
    }
    return block
  }
  const details = (title, content, open = false) => {
    const section = node('details', undefined, 'device-section')
    section.open = open
    section.append(node('summary', title), content)
    return section
  }
  root.replaceChildren()
  root.setAttribute('aria-busy', String(!hardware && !error))
  if (!hardware) {
    const status = node('p', error || '正在读取 Arena 设备配置…', error ? 'device-error' : 'device-status')
    status.setAttribute('role', error ? 'alert' : 'status')
    root.append(status)
    return
  }

  const { joints, sensors, actuation, timing } = hardware
  root.append(list([
    ['机体标识', hardware.body_id],
    ['物理频率', `${scalar(timing.physics_hz)} Hz`],
    ['控制频率', `${scalar(timing.control_hz)} Hz`],
    ['状态频率', `${scalar(timing.state_hz)} Hz`],
  ]))
  const table = node('table', undefined, 'device-joints')
  table.setAttribute('aria-label', '关节限位与默认值')
  const headings = table.createTHead().insertRow()
  for (const title of ['关节', '位置限位', '默认位置', '驱动力限位', '默认 Kp', '默认 Kd']) {
    const heading = node('th', title)
    heading.scope = 'col'
    headings.append(heading)
  }
  const rows = table.createTBody()
  for (const joint of joints) {
    const row = rows.insertRow()
    const name = node('th', joint.name)
    name.scope = 'row'
    row.append(name)
    const effort = joint.type === 'slide' ? 'N' : 'N·m'
    for (const value of [range(joint.position_limits, joint.unit), `${scalar(joint.default_position)} ${joint.unit}`,
      range(joint.effort_limits, effort), scalar(joint.default_kp), scalar(joint.default_kd)])
      row.append(node('td', value))
  }
  const scroll = node('div', undefined, 'device-scroll')
  scroll.tabIndex = 0
  scroll.setAttribute('role', 'region')
  scroll.setAttribute('aria-label', '关节表格')
  scroll.append(table)
  const imu = sensors.imu, camera = sensors.head_camera
  const sensorRows = imu ? [['IMU', `${imu.frame} · ${rate(imu)}`], ['IMU 输出', values(imu.outputs)]] : []
  const outputName = { observation: '几何观测', rgb8: 'RGB · rgb8', depth_f32: '深度 · depth_f32' }
  if (camera) {
    sensorRows.push(['头部相机', `${camera.width} × ${camera.height} · ${camera.frame}`],
      ['相机内参 (fx, fy, cx, cy)', values(camera.intrinsics?.map(scalar))],
      ['相机关节', values(camera.joint_names)])
    for (const [output, info] of Object.entries(camera.output_rates ?? {})) {
      const unit = info.unit ? ` · ${info.unit}` : ''
      sensorRows.push([outputName[output] ?? output, `${rate(info)}${unit}`])
    }
  }
  const controls = [
    ['电机模式', values(actuation.modes?.map(mode => Object.hasOwn(actuation.mode_codes ?? {}, mode)
      ? `${mode} (${actuation.mode_codes[mode]})` : mode))],
    ['命令字段', values(actuation.command_fields)],
  ]
  if (actuation.cmd_type) controls.push(['命令类型', actuation.cmd_type])
  if (actuation.command_constants)
    controls.push(['固定参数', values(Object.entries(actuation.command_constants).map(([key, value]) => `${key}=${value}`))])
  if (actuation.motor_envelope)
    controls.push(['电机保护包络', [actuation.motor_envelope.contract, actuation.motor_envelope.curve].filter(Boolean).join(' · ')])
  if (actuation.referee_balance_fields)
    controls.push(['裁判平衡输入', values(actuation.referee_balance_fields)])
  root.append(details('传感器', list(sensorRows), true), details('控制能力', list(controls), true),
    details(`关节 · ${joints.length}`, scroll))
}
