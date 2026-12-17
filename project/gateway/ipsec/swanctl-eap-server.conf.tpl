# ============================================================
# EAP 服务端(网关收运维/远程人员接入) —— 模板, 由 install-ipsec.sh 渲染
#
# 关键机制: charon 不自己实现任何 EAP 方法, 而是用 eap-radius 插件把
# EAP 报文原样转给 RADIUS 后端(strongSwan 官方文档原话: "The gateway
# itself does not need special support for a specific EAP method")。
# 因此后端换成 EAP-TLS / EAP-TTLS / PEAP-MSCHAPv2 / EAP-SIM 都不用改这里。
#
# 认证分两层:
#   服务器身份  = 证书(local.auth=pubkey) —— 客户端据此确认连的是真网关
#   用户身份    = EAP(remote.auth=eap-radius) —— 由 RADIUS 决定
# ============================================================
pools {
    vpn-pool {
        addrs = @POOL_ADDRS@
    }
}

connections {
    gateway-eap {
        version = 2
        local_addrs  = %any
        remote_addrs = %any
        unique = replace
        proposals = aes256-sha256-modp1024, aes256-sha1-modp1024, aes256-sha256-ecp256, aes256-sha256-modp2048, aes256-sha1-modp2048
        rekey_time = 3600
        dpd_delay = 30
        mobike = yes
        # 连接必须显式绑定地址池, 否则客户端请求虚拟 IP 时 charon 报
        # "no virtual IP found for %any requested by '<id>'" → INTERNAL_ADDRESS_FAILURE
        pools = vpn-pool

        local {
            auth  = pubkey
            certs = @LOCAL_CERT@
            id    = @LOCAL_ID@
        }
        remote {
            auth   = eap-radius
            eap_id = %any
        }

        children {
            net-net {
                local_ts      = @LOCAL_NET@
                # 远程接入客户端拿到的是池内虚拟 IP, 回程流量的 remote_ts 必须覆盖池网段
                # (缺陷: 池与 remote_ts 不相交 → 客户端拿到地址后单向不通)
                remote_ts     = @POOL_CIDR@
                esp_proposals = aes256-sha256, aes256-sha1, aes128-sha256, 3des-sha1, aes256-sha256-modp1024, aes256-sha1-modp1024, aes128-sha256-modp1024, aes256gcm16-ecp256, aes256-sha256-modp2048, aes128-sha256-modp2048
                start_action = none
                close_action = none
                dpd_action   = restart
                life_time    = 3600
                rekey_time   = 0
            }
        }
    }
}
