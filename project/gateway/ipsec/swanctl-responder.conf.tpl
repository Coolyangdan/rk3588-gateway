# ============================================================
# swanctl-responder.conf.tpl —— 响应方(服务端)配置模板
#
# 用途: 板子有公网可达地址(公网 IP / 端口映射), 由【对端主动发起】,
#       板子只接受、不主动探测。渲染后放到 /etc/swanctl/conf.d/gateway-responder.conf
#
# 与发起方模板(swanctl.conf.tpl)的差别只有 4 处:
#   remote_addrs = %any      -> 不再写死对端公网 IP
#   unique       = replace   -> 同一对端重连时替换旧 SA, 不堆积
#   start_action = none      -> 服务端不主动发起
#   close_action = none      -> 对端断开就断开, 本端不反向重建
#
# 占位符(不带 @ 写在这里, 免得渲染时把本行也替换掉): LOCAL_NET / REMOTE_NET / LOCAL_ID / REMOTE_ID
# ============================================================
# 虚拟 IP 池: Windows 原生 IKEv2 客户端会请求一个虚拟 IP, 不给池就是
# INTERNAL_ADDRESS_FAILURE。池网段必须同时出现在 children 的 remote_ts 里,
# 否则客户端拿到地址后回程包不匹配入策略(表现为"能连上但通不了")。
pools {
    vpn-pool {
        addrs = @POOL_ADDRS@
    }
}

connections {
    gateway-responder {
        version      = 2
        local_addrs  = %any
        remote_addrs = %any
        unique       = replace
        pools        = vpn-pool
        proposals    = @IKE_PROPOSALS@
        rekey_time   = 3600
        dpd_delay    = 30
        mobike       = yes

        local {
            auth = psk
            id   = @LOCAL_ID@
        }

        remote {
            # 身份白名单: 只有出示这个 ID 的对端才被接受。
            # 改成 %any 就是"谁连都行"(实验用, 多对端上线必须换证书)。
            auth = psk
            id   = @REMOTE_ID@
        }

        children {
            net-net {
                local_ts      = @LOCAL_NET@
                remote_ts     = @REMOTE_NET@,@POOL_CIDR@
                esp_proposals = @ESP_PROPOSALS@
                start_action  = none
                close_action  = none
                dpd_action    = restart
                life_time     = 3600
                rekey_time    = 0
            }
        }
    }
}
