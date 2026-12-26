// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <string>

namespace BitTorrent
{
    // Preserve existing IPv4, IPv6 and SSL endpoints. Never restore a stale settings snapshot.
    class CompanionListener
    {
    public:
        bool active() const { return !m_suffix.empty(); }

        bool update(std::string &endpoints, const int port)
        {
            const auto original = endpoints;
            if (active() && endpoints.ends_with(m_suffix))
                endpoints.resize(endpoints.size() - m_suffix.size());
            m_suffix.clear();
            if ((port > 0) && (port <= 65535) && !endpoints.empty())
            {
                const auto address = "[::1]:" + std::to_string(port);
                if (("," + endpoints + ",").find("," + address + ",") == std::string::npos)
                {
                    m_suffix = "," + address;
                    endpoints += m_suffix;
                }
            }
            return original != endpoints;
        }

    private:
        std::string m_suffix;
    };
}
