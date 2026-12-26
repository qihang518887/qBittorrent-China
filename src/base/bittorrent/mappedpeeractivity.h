// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <cstdint>
#include <map>
#include <utility>

namespace BitTorrent
{
    // One instance per verified mapping generation. Never infer reachability from traffic.
    class MappedPeerActivity
    {
    public:
        struct Flow
        {
            std::uint32_t localIp;
            std::uint16_t localPort;
            std::uint32_t remoteIp;
            std::uint16_t remotePort;
            bool incomingIPv4TCP;
            std::int64_t downloaded;
            std::int64_t uploaded;
        };

        MappedPeerActivity(const std::uint32_t localIp, const std::uint16_t listenPort)
            : m_localIp {localIp}
            , m_listenPort {listenPort}
        {
        }

        void observe(const Flow &flow)
        {
            if (!flow.incomingIPv4TCP || !m_localIp || !m_listenPort
                || (flow.localIp != m_localIp) || (flow.localPort != m_listenPort)
                || !flow.remoteIp || !flow.remotePort || (flow.downloaded < 0) || (flow.uploaded < 0))
            {
                return;
            }

            m_current[{flow.remoteIp, flow.remotePort}] = {flow.downloaded, flow.uploaded};
        }

        // Call once after sampling all torrents. A new socket, a counter reset or a
        // missing sample cannot suppress the heartbeat. Forget disconnected peers.
        bool finishSample()
        {
            bool active = false;
            for (const auto &[endpoint, counters] : m_current)
            {
                const auto it = m_previous.find(endpoint);
                if ((it != m_previous.end()) && (counters.first >= it->second.first)
                    && (counters.second >= it->second.second) && (counters != it->second))
                {
                    active = true;
                    break;
                }
            }
            m_previous.swap(m_current);
            m_current.clear();
            return active;
        }

    private:
        using Samples = std::map<std::pair<std::uint32_t, std::uint16_t>, std::pair<std::int64_t, std::int64_t>>;
        std::uint32_t m_localIp;
        std::uint16_t m_listenPort;
        Samples m_previous;
        Samples m_current;
    };
}
