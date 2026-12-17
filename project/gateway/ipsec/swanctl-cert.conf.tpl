# ============================================================
# X.509 双向证书认证(PUBKEY) —— 模板, 由 install-ipsec.sh 渲染
#
# 与 PSK 的区别: 密钥不再"两端共用一个字符串", 而是每端一张证书 + 一把私钥,
# 双方都信任同一个 CA。私钥只在各自机器上, 线上只交换证书 —— 这是生产首选。
#
# 渲染参数:
#   @CONN_NAME@    连接名(gateway-cert / gateway-cert-responder)
#   @REMOTE_ADDRS@ 发起方写对端公网 IP, 响应方写 %any
#   @START_ACTION@ 发起方 trap, 响应方 none
#   @CLOSE_ACTION@ 发起方 trap, 响应方 none
#   @LOCAL_CERT@   本端证书(含公钥)
#   @CA_CERT@      校验对端证书用的 CA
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
    @CONN_NAME@ {
        version = 2
        local_addrs  = %any
        remote_addrs = @REMOTE_ADDRS@
        proposals = @IKE_PROPOSALS@
        rekey_time = 3600
        dpd_delay = 30
        mobike = yes
        unique = replace
        pools = vpn-pool

        local {
            auth  = pubkey
            certs = @LOCAL_CERT@
            id    = @LOCAL_ID@
        }
        remote {
            auth    = pubkey
            cacerts = @CA_CERT@
            id      = @REMOTE_ID@
        }

        children {
            net-net {
                local_ts  = @LOCAL_NET@
                remote_ts = @REMOTE_NET@,@POOL_CIDR@
                esp_proposals = @ESP_PROPOSALS@
                start_action = @START_ACTION@
                close_action = @CLOSE_ACTION@
                dpd_action   = restart
                life_time    = 3600
                rekey_time   = 0
            }
        }
    }
}
