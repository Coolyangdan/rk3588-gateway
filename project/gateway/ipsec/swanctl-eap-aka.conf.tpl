# ============================================================
# EAP-AKA 客户端(网关主动连运营商/对端) —— 模板, 由 install-ipsec.sh 渲染
#
# 角色固定是"客户端": 认证靠 SIM/USIM 里的长期密钥 K, 由 EAP 报文里的
# RAND/AUTN 挑战驱动。网关自己不做 AKA 服务端(原因见文档)。
#
# 前置条件(缺一不可):
#   1) eap-aka 插件          libstrongswan-eap-aka.so
#   2) SIM 提供者插件         eap-sim-pcsc(读卡器) 或 eap-aka-3gpp(软 SIM)
#      —— 这两个发行版里没有, 要按源码自己编: sudo bash build-aka-provider.sh
#      装好后 charon 才能在 EAP-AKA 协商里算出 MILENAGE 响应
#   3) 服务端用证书证明身份   所以还需要 CA + 对端 ID
# ============================================================
connections {
    gateway-eap-aka {
        version = 2
        local_addrs  = %any
        remote_addrs = @REMOTE_GW@
        proposals = @IKE_PROPOSALS@
        rekey_time = 3600
        dpd_delay = 30
        mobike = yes

        local {
            auth   = eap-aka
            id     = @LOCAL_ID@
            eap_id = @EAP_ID@
        }
        remote {
            auth    = pubkey
            cacerts = @CA_CERT@
            id      = @REMOTE_ID@
        }

        children {
            net-net {
                local_ts  = @LOCAL_NET@
                remote_ts = @REMOTE_NET@
                esp_proposals = @ESP_PROPOSALS@
                start_action = trap
                close_action = trap
                dpd_action   = restart
                life_time    = 3600
                rekey_time   = 0
            }
        }
    }
}
