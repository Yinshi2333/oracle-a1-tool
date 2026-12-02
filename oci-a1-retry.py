#!/usr/bin/env python3
"""Oracle Always Free A1 抢容量（窗口调度 · 保守模式）

调度规则（北京时间 UTC+8，与服务器时区无关，脚本内部换算）：
  · 每天 08:00–09:00 之间随机挑选一个时刻开始（08:00–08:59 内任意分钟）
  · 每次尝试出结果后，隔 10 分钟再试
  · 连续 3 次未成功 → 隔 2 小时再试
  · 单日最多 30 次；成功即写 success.flag、发邮件通知并彻底停止（绝不会开第二台）
  · 硬上限 2 OCPU / 12 GB，超出直接拒绝执行，从代码层面避免产生费用

用法：
  python3 oci-a1-retry.py --tick        # 给 cron 每 10 分钟调用，脚本自己判断该不该跑
  python3 oci-a1-retry.py --run-now     # 立刻开始今天的序列（手工排障用）
  python3 oci-a1-retry.py --dry-run     # 只做环境自检，不创建实例
  python3 oci-a1-retry.py --status      # 查看今日进度
  python3 oci-a1-retry.py --once        # 只真打一次，看接口返回什么
  python3 oci-a1-retry.py --mail-test   # 试发一封邮件，验证通知通道
  python3 oci-a1-retry.py --expand-boot --boot 190   # 把已抢到的 A1 启动卷扩到 190 GB
  python3 oci-a1-retry.py --reset       # 清除成功标记（确实要开第二台时才用）
"""
import argparse
import fcntl
import json
import os
import random
import sys
import time
import traceback
from datetime import datetime, timedelta

# ---------------- 时区：固定北京时间，不依赖服务器 TZ ----------------
try:
    from zoneinfo import ZoneInfo

    CN = ZoneInfo("Asia/Shanghai")
except Exception:  # 极简系统没有 tzdata 时退化为固定 +8
    from datetime import timezone

    CN = timezone(timedelta(hours=8))

# ---------------- 调度常量 ----------------
WINDOW_START_H = 5      # 窗口起点 05:00
WINDOW_END_H = 6        # 窗口终点 06:00（随机目标点落在 [05:00, 05:59]）
LATE_HOUR = 10          # 过了 10:00 当天不再"新开"序列（错过就等明天）
STOP_HOUR = 23          # 23:00 之后不再安排新的尝试
GAP_NORMAL = 480        # 普通间隔：8 分钟
GAP_ROUND = 1200        # 每轮结束后的长间隔：20 分钟
ROUND_SIZE = 5          # 每 5 次算一轮
MAX_PER_DAY = 50        # 每天最多 50 次（约 13:20-14:19 跑完）

# ---------------- 路径 ----------------
BASE = os.path.expanduser("~/.oci-a1")
os.makedirs(BASE, exist_ok=True)
LOG = os.path.join(BASE, "retry.log")
STATE = os.path.join(BASE, "state.json")
FLAG = os.path.join(BASE, "success.flag")
LOCK = os.path.join(BASE, "run.lock")
MAIL = os.path.join(BASE, "mail.conf")


def log(msg):
    line = f"{datetime.now(CN):%Y-%m-%d %H:%M:%S}  {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def today_str():
    return f"{datetime.now(CN):%Y-%m-%d}"


# ---------------- 邮件通知 ----------------
def mail_conf():
    if not os.path.exists(MAIL):
        return None
    try:
        with open(MAIL, encoding="utf-8") as f:
            c = json.load(f)
        return c if c.get("auth_code") else None
    except Exception as ex:
        log(f"  （mail.conf 读取失败：{ex}）")
        return None


def notify(subject, body):
    """发通知邮件；未配置时只在日志里留痕，不影响主流程"""
    c = mail_conf()
    if not c:
        log("  （未配置邮件通知，跳过；见 ~/.oci-a1/mail.conf）")
        return False
    import smtplib
    from email.header import Header
    from email.mime.text import MIMEText

    sender = c.get("user") or c.get("to")
    to = c.get("to")
    msg = MIMEText(body, "plain", "utf-8")
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = Header(subject, "utf-8")

    host = c.get("smtp_host") or "smtp.163.com"
    port = int(c.get("smtp_port") or 465)
    try:
        if port == 465:
            srv = smtplib.SMTP_SSL(host, port, timeout=30)
        else:
            srv = smtplib.SMTP(host, port, timeout=30)
            srv.starttls()
        srv.login(sender, c["auth_code"])
        srv.sendmail(sender, [to], msg.as_string())
        srv.quit()
        log(f"  📧 通知邮件已发送 → {to}")
        return True
    except Exception as ex:
        log(f"  ⚠️ 邮件发送失败：{type(ex).__name__}: {ex}")
        return False


# ---------------- 状态 ----------------
def load_state():
    st = {"day": today_str(), "target": None, "attempts": 0, "done": False}
    try:
        with open(STATE, encoding="utf-8") as f:
            old = json.load(f)
    except Exception:
        old = {}
    if old.get("day") == today_str():
        st.update({k: old.get(k, st[k]) for k in st})
    else:
        # 新的一天：次数清零、重新抽随机时刻，收工标记也清零
        # （是否已经抢到由 success.flag 判断，不能把昨天的 done 带过来，否则调度会永久停摆）
        st["done"] = False
    return st


def save_state(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, STATE)


def ensure_target(st):
    """给今天抽一个 08:00–08:59 之间的随机开始时刻"""
    if st.get("target"):
        return st["target"]
    minute = random.randint(0, 59)
    st["target"] = f"{WINDOW_START_H:02d}:{minute:02d}"
    save_state(st)
    return st["target"]


def target_dt(st):
    hh, mm = map(int, ensure_target(st).split(":"))
    now = datetime.now(CN)
    return now.replace(hour=hh, minute=mm, second=random.randint(0, 59), microsecond=0)


def acquire_lock():
    """非阻塞排他锁：同一时刻只允许一个实例在跑"""
    f = open(LOCK, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


# ---------------- OCI 环境准备 ----------------
def prepare(a):
    try:
        import oci
    except ImportError:
        sys.exit("缺少依赖：sudo pip3 install oci")

    if a.ocpus > 2 or a.mem > 12:
        sys.exit("超出 Always Free 上限（2026-06-15 起为 2 OCPU / 12 GB），已拒绝执行")
    if a.boot < 50:
        sys.exit("启动卷不能小于 50 GB（甲骨文硬限制，2026-11 实测），已拒绝执行")
    if a.boot > 200:
        sys.exit("启动卷超出 Always Free 磁盘总额（200 GB），已拒绝执行")

    cfg = oci.config.from_file()
    tenancy = cfg["tenancy"]
    compute = oci.core.ComputeClient(cfg)
    network = oci.core.VirtualNetworkClient(cfg)
    identity = oci.identity.IdentityClient(cfg)

    # 保险：账号里已经有 A1 就别再开了
    try:
        existing = [
            i for i in compute.list_instances(tenancy).data
            if i.shape.startswith("VM.Standard.A1")
            and i.lifecycle_state in ("RUNNING", "PROVISIONING", "STARTING", "STOPPED")
        ]
    except Exception:
        existing = []
    if existing:
        i = existing[0]
        log(f"⚠️ 账号内已存在 A1 实例：{i.display_name} ({i.lifecycle_state}) id={i.id}")
        log("   不再创建第二台，写入成功标记并退出")
        open(FLAG, "w").write(f"{datetime.now(CN):%Y-%m-%d %H:%M:%S} existing:{i.id}\n")
        notify(
            "【引识】检测到账号内已有 A1 实例",
            f"时间：{datetime.now(CN):%Y-%m-%d %H:%M:%S}\n"
            f"实例：{i.display_name}\n状态：{i.lifecycle_state}\nID：{i.id}\n"
            f"脚本不会重复创建，任务已停止。\n",
        )
        return None

    log("=== 开始检查环境 ===")
    ads = identity.list_availability_domains(tenancy).data
    log(f"可用域: {', '.join(x.name for x in ads)}")

    imgs = compute.list_images(
        tenancy, operating_system="Canonical Ubuntu",
        operating_system_version="22.04", shape="VM.Standard.A1.Flex",
        sort_by="TIMECREATED", sort_order="DESC").data
    if not imgs:
        sys.exit("找不到 Ubuntu 22.04 ARM 镜像")
    img = imgs[0]
    log(f"镜像: {img.display_name}")

    subnet = None
    for v in network.list_vcns(tenancy).data:
        for s in network.list_subnets(tenancy, vcn_id=v.id).data:
            if not s.prohibit_public_ip_on_vnic:
                subnet = s
                break
        if subnet:
            break
    if not subnet:
        sys.exit("找不到可分配公网 IP 的子网")
    log(f"子网: {subnet.display_name} ({subnet.cidr_block})")

    pub = ""
    for p in ("/home/yinshi/.ssh/authorized_keys", "/root/.ssh/authorized_keys"):
        if os.path.exists(p):
            pub = open(p).readline().strip()
            break
    if not pub:
        sys.exit("找不到 SSH 公钥（用于登录新实例）")
    log(f"SSH 公钥: ...{pub[-24:]}")

    # 磁盘实际占用：启动卷挂在实例上，list_boot_volumes 在根 compartment 里常返回空，
    # 因此按「实例 → 启动卷挂载 → 卷大小」逐台累加，再补上附加卷
    used = 0.0
    bv_client = oci.core.BlockstorageClient(cfg)
    try:
        for inst in compute.list_instances(tenancy).data:
            atts = compute.list_boot_volume_attachments(
                compartment_id=tenancy,
                availability_domain=inst.availability_domain,
                instance_id=inst.id).data
            for att in atts:
                used += bv_client.get_boot_volume(att.boot_volume_id).data.size_in_gbs or 0
        for v in bv_client.list_volumes(compartment_id=tenancy).data:
            used += v.size_in_gbs or 0
    except Exception as ex:
        log(f"  （磁盘占用读取失败：{ex}）")
    log("=== 免费额度核对 ===")
    log(f"  CPU/内存 : {a.ocpus:g} OCPU / {a.mem:g} GB   (Always Free 上限 2 / 12) ✓")
    log(f"  启动卷   : {a.boot} GB             (Always Free 磁盘总额 200 GB，已用 {used:.0f} GB)")
    log(f"  公网 IPv4: 创建时自动分配（临时公网 IP，不计费）✓")
    if used + a.boot > 200:
        over = used + a.boot - 200
        log(f"  ⚠️ 磁盘超额度：{used:.0f}+{a.boot}={used + a.boot:.0f} GB，超出 {over:.0f} GB")
        log(f"     超出部分按块存储计价约 ${over * 0.0255:.2f}/月（迁移完旧实例并删卷后归零）")
    log(f"计划: {a.ocpus:g} OCPU / {a.mem:g} GB 内存 / 启动卷 {a.boot} GB / 公网 IP 自动分配")

    return {"oci": oci, "tenancy": tenancy, "compute": compute,
            "network": network, "ads": ads, "img": img, "subnet": subnet, "pub": pub}


# ---------------- 单次尝试 ----------------
def attempt(env, a, n):
    """返回 'ok' / 'retry' / 'fatal'"""
    oci = env["oci"]
    for ad in env["ads"]:
        try:
            details = oci.core.models.LaunchInstanceDetails(
                compartment_id=env["tenancy"],
                availability_domain=ad.name,
                shape="VM.Standard.A1.Flex",
                shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                    ocpus=a.ocpus, memory_in_gbs=a.mem),
                source_details=oci.core.models.InstanceSourceViaImageDetails(
                    image_id=env["img"].id, boot_volume_size_in_gbs=a.boot),
                create_vnic_details=oci.core.models.CreateVnicDetails(
                    subnet_id=env["subnet"].id,
                    assign_public_ip=True,
                    assign_private_dns_record=True),
                display_name=a.name,
                metadata={"ssh_authorized_keys": env["pub"]},
            )
            inst = env["compute"].launch_instance(details).data
            log(f"🎉 第 {n} 次尝试 · {ad.name} · 创建成功！id={inst.id}")
            log("   等待实例就绪（约 1-2 分钟）…")
            oci.wait_until(env["compute"], env["compute"].get_instance(inst.id),
                           "lifecycle_state", "RUNNING", max_wait_seconds=600)
            vnics = env["compute"].list_vnic_attachments(
                env["tenancy"], instance_id=inst.id).data
            ip = "（到控制台查看）"
            if vnics:
                v = env["network"].get_vnic(vnics[0].vnic_id).data
                ip = v.public_ip or ip
            log(f"   公网 IP: {ip}")
            with open(FLAG, "w", encoding="utf-8") as f:
                f.write(f"{datetime.now(CN):%Y-%m-%d %H:%M:%S} {inst.id} {ip}\n")
            notify(
                "【引识】甲骨文 A1 已抢到容量，实例创建成功",
                f"时间：{datetime.now(CN):%Y-%m-%d %H:%M:%S}\n"
                f"第 {n} 次尝试命中，可用域：{ad.name}\n"
                f"规格：{a.ocpus:g} OCPU / {a.mem:g} GB 内存 / 启动卷 {a.boot} GB\n"
                f"公网 IP：{ip}\n"
                f"实例 ID：{inst.id}\n"
                f"登录用户：yinshi（沿用现有 SSH 公钥）\n\n"
                f"调度已自动停止，不会创建第二台。\n"
                f"接下来：迁移网站 → 改 Cloudflare A 记录 → 删除旧 E2 实例与 177 GB 卷 → "
                f"启动卷扩到 190 GB（留 10 GB 余量）。\n",
            )
            return "ok"
        except oci.exceptions.ServiceError as e:
            msg = (e.message or "").lower()
            if "capacity" in msg or "out of host" in msg:
                log(f"第 {n} 次 | {ad.name} | 容量不足，稍后重试")
            elif e.code in ("LimitExceeded", "QuotaExceeded"):
                log(f"第 {n} 次 | 额度已满：{e.message}（停止今日尝试）")
                return "fatal"
            elif e.status in (401, 404):
                log(f"第 {n} 次 | 配置或权限错误：{e.code} {e.message}")
                return "fatal"
            elif e.status == 429:
                log(f"第 {n} 次 | {ad.name} | 请求过于频繁（429），本日推迟")
                return "retry"
            else:
                log(f"第 {n} 次 | {ad.name} | {e.code}: {str(e.message)[:120]}")
        except Exception as ex:
            log(f"第 {n} 次 | 异常: {ex}")
            traceback.print_exc()
    return "retry"


# ---------------- 当日序列 ----------------
def run_day(a, st):
    env = prepare(a)
    if env is None:            # 已存在 A1，直接收工
        st["done"] = True
        save_state(st)
        return 0

    while st["attempts"] < MAX_PER_DAY:
        now = datetime.now(CN)
        if now.hour >= STOP_HOUR:
            log(f"已到 {STOP_HOUR}:00，今日不再安排尝试")
            break

        st["attempts"] += 1
        save_state(st)
        n = st["attempts"]
        log(f"—— 今日第 {n}/{MAX_PER_DAY} 次尝试 ({now:%H:%M:%S}) ——")

        r = attempt(env, a, n)
        if r == "ok":
            st["done"] = True
            save_state(st)
            log(f"✅ 成功，今日共尝试 {n} 次，调度停止（不会创建第二台）")
            return 0
        if r == "fatal":
            st["done"] = True
            save_state(st)
            log("遇到不可重试错误，今日停止")
            notify(
                "【引识】A1 抢容量遇到不可重试错误，已停止",
                f"时间：{datetime.now(CN):%Y-%m-%d %H:%M:%S}\n"
                f"今日在第 {n} 次尝试遇到权限/配置类错误，脚本已停止，不会继续空转。\n"
                f"请登录服务器查看：tail -30 ~/.oci-a1/retry.log\n",
            )
            return 2
        if st["attempts"] >= MAX_PER_DAY:
            break

        gap = GAP_ROUND if n % ROUND_SIZE == 0 else GAP_NORMAL
        gap += random.randint(-20, 20)      # 微小抖动，避免整点规律
        nxt = datetime.now(CN) + timedelta(seconds=gap)
        label = "2 小时" if gap > 3600 else "10 分钟"
        if nxt.hour >= STOP_HOUR or nxt.date() != datetime.now(CN).date():
            log(f"下一次 {nxt:%H:%M} 会跨天，今日到此为止（已尝试 {n} 次）")
            break
        log(f"本轮第 {n % ROUND_SIZE or ROUND_SIZE} 次结束 → 隔约{label}，{nxt:%H:%M:%S} 再试")
        sleep_until(nxt)

    st["done"] = True
    save_state(st)
    end = datetime.now(CN)
    log(f"今日结束，共尝试 {st['attempts']} 次，未抢到容量；明天 05:00–06:00 自动继续")
    notify(
        "【引识】甲骨文 A1 今日抢容量结束 · 未抢到",
        f"日期：{end:%Y-%m-%d}\n"
        f"结束时间：{end:%Y-%m-%d %H:%M:%S}\n"
        f"今日尝试：{st['attempts']}/{MAX_PER_DAY} 次（每个时刻轮询 3 个可用域）\n"
        f"结果：未抢到容量，各可用域均未命中。\n"
        f"说明：A1 属共享算力，有人释放才有货，未抢到属正常情况，请继续等待。\n"
        f"明天：{WINDOW_START_H:02d}:00–{WINDOW_END_H:02d}:00 之间随机起点，自动继续尝试。\n"
        f"明细：登录服务器执行 tail -40 ~/.oci-a1/retry.log\n",
    )
    return 1


def sleep_until(dt):
    while True:
        left = (dt - datetime.now(CN)).total_seconds()
        if left <= 0:
            return
        time.sleep(min(left, 30))


# ---------------- 迁移后扩容 ----------------
def expand_boot(a):
    """把已抢到的 A1 启动卷扩到指定大小（在线扩容，不用关机）"""
    import oci

    cfg = oci.config.from_file()
    tenancy = cfg["tenancy"]
    compute = oci.core.ComputeClient(cfg)
    block = oci.core.BlockstorageClient(cfg)

    a1 = [i for i in compute.list_instances(tenancy).data
          if i.shape.startswith("VM.Standard.A1")]
    if not a1:
        log("账号内没有 A1 实例，跳过扩容")
        return 1
    inst = a1[0]
    log(f"目标实例：{inst.display_name} ({inst.lifecycle_state}) {inst.shape}")

    atts = compute.list_boot_volume_attachments(
        compartment_id=tenancy,
        availability_domain=inst.availability_domain,
        instance_id=inst.id).data
    if not atts:
        log("找不到启动卷挂载")
        return 1
    bv = block.get_boot_volume(atts[0].boot_volume_id).data
    log(f"启动卷当前 {bv.size_in_gbs} GB")

    if bv.size_in_gbs >= a.boot:
        log(f"已不小于 {a.boot} GB，无需扩容")
        return 0
    if a.boot > 200:
        log(f"{a.boot} GB 超出 Always Free 磁盘总额 200 GB，拒绝执行")
        return 1

    block.update_boot_volume(
        bv.id,
        oci.core.models.UpdateBootVolumeDetails(size_in_gbs=a.boot)).data
    log(f"已提交扩容：{bv.size_in_gbs} → {a.boot} GB")
    log("等 1 分钟后在实例上执行：")
    log("  sudo dd iflag=direct if=/dev/oracleoci/oraclevda of=/dev/null count=1 || true")
    log(f"  echo 1 | sudo tee /sys/class/block/oraclevda/device/rescan")
    log("  sudo growpart /dev/oraclevda 1 && sudo resize2fs /dev/oraclevda1")
    log("  df -h /")
    return 0


# ---------------- 入口 ----------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ocpus", type=float, default=2)
    ap.add_argument("--mem", type=float, default=12)
    ap.add_argument("--boot", type=int, default=50, help="启动卷 GB，甲骨文下限 50GB")
    ap.add_argument("--name", default="yinshi-a1")
    ap.add_argument("--tick", action="store_true", help="cron 每 10 分钟调用，脚本自行判断")
    ap.add_argument("--run-now", action="store_true", help="立刻开始今天的序列")
    ap.add_argument("--once", action="store_true", help="只尝试一次就退出（实测用，不计入当日配额）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--mail-test", action="store_true", help="试发一封邮件验证通知通道")
    ap.add_argument("--expand-boot", action="store_true", help="把 A1 启动卷扩到 --boot 指定大小")
    a = ap.parse_args()

    if a.mail_test:
        ok = notify(
            "【引识】邮件通知测试",
            f"这是一封测试邮件，收到说明 A1 抢到后的通知通道正常。\n"
            f"发送时间：{datetime.now(CN):%Y-%m-%d %H:%M:%S}\n"
            f"每日上限：{MAX_PER_DAY} 次\n",
        )
        return 0 if ok else 1

    if a.expand_boot:
        return expand_boot(a)

    if a.reset:
        if os.path.exists(FLAG):
            os.remove(FLAG)
            print("已清除成功标记")
        for p in (STATE,):
            if os.path.exists(p):
                os.remove(p)
        print("已重置今日状态")
        return 0

    st = load_state()

    if a.status:
        print(f"日期      : {st['day']}")
        print(f"随机开始点: {st.get('target') or '（尚未抽取）'}")
        print(f"今日已尝试: {st['attempts']}/{MAX_PER_DAY}")
        print(f"今日结束  : {'是' if st['done'] else '否'}")
        mc = mail_conf()
        print(f"邮件通知  : {'已配置 → ' + mc['to'] if mc else '未配置（~/.oci-a1/mail.conf）'}")
        print(f"成功标记  : {'有 ' + open(FLAG).read().strip() if os.path.exists(FLAG) else '无'}")
        if os.path.exists(LOG):
            print("--- 最近 8 行日志 ---")
            for line in open(LOG, encoding="utf-8").readlines()[-8:]:
                print(line.rstrip())
        return 0

    if a.dry_run:
        env = prepare(a)
        log("dry-run 结束，环境正常" if env else "dry-run：已存在 A1")
        return 0

    if a.once:
        env = prepare(a)
        if env is None:
            return 0
        log("—— 单次实测（不计入当日配额）——")
        r = attempt(env, a, 1)
        log({"ok": "单次实测：创建成功", "fatal": "单次实测：遇到不可重试错误",
             "retry": "单次实测：本次未抢到（容量不足），每日调度会继续"}[r])
        return 0 if r == "ok" else 1

    target = ensure_target(st)
    log(f"[调度] 今日随机开始点 {target}，上限 {MAX_PER_DAY} 次，间隔 8 分钟 / 每 5 次后 20 分钟")

    if os.path.exists(FLAG):
        log("[调度] 已存在成功标记，本次不执行。需要再开请在控制台确认后 --reset")
        return 0

    if a.run_now:
        lock = acquire_lock()
        if not lock:
            log("[调度] 已有实例在运行，退出")
            return 0
        return run_day(a, st)

    if not a.tick:
        ap.print_help()
        return 0

    # ---- tick 模式 ----
    now = datetime.now(CN)
    tdt = target_dt(st)

    if now < tdt:
        # 还没到今天的随机点，安静退出（cron 每 10 分钟会再来）
        return 0

    if st["attempts"] == 0 and now.hour >= LATE_HOUR:
        log(f"[调度] 今日窗口已过（现在 {now:%H:%M}，目标 {target}），等明天，不补跑")
        st["done"] = True
        save_state(st)
        return 0

    if st["done"] or st["attempts"] >= MAX_PER_DAY:
        return 0

    lock = acquire_lock()
    if not lock:
        return 0            # 序列正在另一个进程里跑
    return run_day(a, st)


if __name__ == "__main__":
    sys.exit(main())
