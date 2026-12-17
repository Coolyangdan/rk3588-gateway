# ============================================================
# swanctl 连接模板 —— 模板占位符由 install-ipsec.sh 用 sed 渲染
# 占位符(不带 @ 写在这里, 免得渲染时把本行也替换掉): LOCAL_NET / REMOTE_NET / REMOTE_GW / LOCAL_ID / REMOTE_ID
# 落盘位置: /etc/swanctl/conf.d/gateway.conf
# PSK 不放这里, 单独写 /etc/swanctl/psk.txt (chmod 600)
# ============================================================
connections {
    gateway-net {
        version     = 2
        local_addrs = %any
        remote_addrs = @REMOTE_GW@
        proposals    = @IKE_PROPOSALS@
        rekey_time   = 3600
        dpd_delay    = 30
        mobike       = yes

        local {
            auth = psk
            id   = @LOCAL_ID@
        }
        remote {
            auth = psk
            id   = @REMOTE_ID@
        }

        children {
            net-net {
                # 站点到站点: 两边各一段内网, 走隧道互通
                local_ts  = @LOCAL_NET@
                remote_ts = @REMOTE_NET@
                # AEAD 优先(aes-gcm 内核已内置, 不依赖 authenc)
                esp_proposals = @ESP_PROPOSALS@
                start_action  = trap      # 有流量才协商, 平时不占资源
                close_action  = trap
                dpd_action    = restart   # 对端掉线自动重建
                life_time     = 3600
                rekey_time    = 0
            }
        }
    }
}
