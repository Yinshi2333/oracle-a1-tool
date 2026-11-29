#!/usr/bin/env python3
"""Oracle Always Free A1 抢容量脚本（保守模式）
依赖: pip3 install oci
用法: sudo python3 oci-a1-retry.py [--ocpus 4] [--mem 24] [--boot 20] [--interval 540] [--days 3] [--dry-run]
"""
import argparse, json, os, random, sys, time, traceback
from datetime import datetime, timedelta

try:
    import oci
except ImportError:
    sys.exit("缺少依赖：sudo pip3 install oci")

LOG = os.path.expanduser("~/.oci-a1/retry.log")
os.makedirs(os.path.dirname(LOG), exist_ok=True)


def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ocpus", type=float, default=2)
    ap.add_argument("--mem", type=float, default=12)
    ap.add_argument("--boot", type=int, default=20, help="启动卷 GB（Always Free 磁盘总额 200G）")
    ap.add_argument("--interval", type=int, default=540, help="两次尝试间隔秒数")
    ap.add_argument("--days", type=float, default=3, help="最多跑几天")
    ap.add_argument("--name", default="yinshi-a1")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    # ---- Always Free 硬上限校验，超了直接拒绝，避免产生费用 ----
    if a.ocpus > 2 or a.mem > 12:
        sys.exit("超出 Always Free 上限（2026-06-15 起为 2 OCPU / 12 GB），已拒绝执行")
    if a.boot > 200:
        sys.exit("启动卷超出 Always Free 磁盘总额（200 GB），已拒绝执行")

    cfg = oci.config.from_file()
    tenancy = cfg["tenancy"]
    compute = oci.core.ComputeClient(cfg)
    network = oci.core.VirtualNetworkClient(cfg)
    identity = oci.identity.IdentityClient(cfg)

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

    used = 0
    try:
        for bv in oci.core.BlockstorageClient(cfg).list_boot_volumes(tenancy).data:
            used += bv.size_in_gbs or 0
    except Exception:
        pass
    log("=== 免费额度核对 ===")
    log(f"  CPU/内存 : {a.ocpus:g} OCPU / {a.mem:g} GB   (Always Free 上限 2 / 12) ✓")
    log(f"  启动卷   : {a.boot} GB             (Always Free 磁盘总额 200 GB，已用 {used:.0f} GB)")
    log(f"  公网 IPv4: 创建时自动分配（临时公网 IP，不计费）✓")
    if used + a.boot > 200:
        log(f"  ⚠️ 警告：磁盘会超出 200 GB 免费额度（{used:.0f}+{a.boot}>{200}），请减小 --boot")
    log(f"计划: {a.ocpus:g} OCPU / {a.mem:g} GB 内存 / 启动卷 {a.boot} GB / 公网 IP 自动分配")
    if a.dry_run:
        log("dry-run 结束，环境正常")
        return 0

    deadline = datetime.now() + timedelta(days=a.days)
    attempt = 0
    while datetime.now() < deadline:
        attempt += 1
        for ad in ads:
            try:
                details = oci.core.models.LaunchInstanceDetails(
                    compartment_id=tenancy,
                    availability_domain=ad.name,
                    shape="VM.Standard.A1.Flex",
                    shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                        ocpus=a.ocpus, memory_in_gbs=a.mem),
                    source_details=oci.core.models.InstanceSourceViaImageDetails(
                        image_id=img.id, boot_volume_size_in_gbs=a.boot),
                    create_vnic_details=oci.core.models.CreateVnicDetails(
                        subnet_id=subnet.id,
                        assign_public_ip=True,
                        assign_private_dns_record=True),
                    display_name=a.name,
                    metadata={"ssh_authorized_keys": pub},
                )
                inst = compute.launch_instance(details).data
                log(f"🎉 创建成功！AD={ad.name} id={inst.id}")
                log(f"   正在等待实例就绪（约 1-2 分钟）…")
                oci.wait_until(compute, compute.get_instance(inst.id),
                               "lifecycle_state", "RUNNING", max_wait_seconds=600)
                vnics = compute.list_vnic_attachments(tenancy, instance_id=inst.id).data
                ip = "（到控制台查看）"
                if vnics:
                    v = network.get_vnic(vnics[0].vnic_id).data
                    ip = v.public_ip or ip
                log(f"   公网 IP: {ip}")
                return 0
            except oci.exceptions.ServiceError as e:
                msg = (e.message or "").lower()
                if "capacity" in msg or "out of host" in msg:
                    log(f"第 {attempt} 次 | {ad.name} | 容量不足，稍后重试")
                elif e.code in ("LimitExceeded", "QuotaExceeded"):
                    log(f"额度已满：{e.message}（不再重试）")
                    return 2
                elif e.status in (401, 404):
                    log(f"配置或权限错误：{e.code} {e.message}")
                    return 2
                else:
                    log(f"第 {attempt} 次 | {ad.name} | {e.code}: {e.message[:120]}")
            except Exception as ex:
                log(f"第 {attempt} 次 | 异常: {ex}")
                traceback.print_exc()
        sleep = a.interval + random.randint(-45, 45)
        log(f"本轮结束，{sleep} 秒后重试（剩余 {max(0,(deadline-datetime.now()).total_seconds()/3600):.1f} 小时）")
        time.sleep(max(60, sleep))
    log("达到设定时限仍未成功，退出")
    return 1


if __name__ == "__main__":
    sys.exit(main())
