// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once

#include <cstdint>
#include <optional>
#include <string_view>

namespace BitTorrent::Stun
{
    struct Mapping
    {
        std::uint32_t ip;
        std::uint16_t port;
        bool operator==(const Mapping &) const = default;
    };

    // Invalid lengths go straight to the parser for rejection, never wait for EOF.
    inline bool needsMoreData(const std::string_view data)
    {
        if (data.size() < 20)
            return true;
        const auto length = (static_cast<unsigned char>(data[2]) << 8) | static_cast<unsigned char>(data[3]);
        return ((length % 4) == 0) && (data.size() < (20U + length));
    }

    // Parse exactly one completed RFC 8489 Binding success response, not a TCP prefix.
    inline std::optional<Mapping> parseBinding(const std::string_view data, const std::string_view transaction)
    {
        const auto word = [data](const std::size_t pos) -> unsigned int
        {
            return (static_cast<unsigned char>(data[pos]) << 8) | static_cast<unsigned char>(data[pos + 1]);
        };
        if ((data.size() < 20) || (transaction.size() != 12) || (word(0) != 0x0101)
            || (word(2) + 20 != data.size()) || (word(2) % 4 != 0)
            || (word(4) != 0x2112) || (word(6) != 0xa442) || (data.substr(8, 12) != transaction))
        {
            return std::nullopt;
        }

        std::optional<Mapping> result;
        for (std::size_t pos = 20; pos < data.size();)
        {
            const auto type = word(pos);
            const auto len = word(pos + 2);
            pos += 4;
            if (len > (data.size() - pos))
                return std::nullopt;

            if ((type == 0x0020) || (type == 0x0001))
            {
                if ((len != 8) || (data[pos + 1] != 1))
                    return std::nullopt;

                const std::uint32_t mask = (type == 0x0020) ? 0x2112a442U : 0U;
                const auto ip = ((word(pos + 4) << 16) | word(pos + 6)) ^ mask;
                const auto port = static_cast<std::uint16_t>(word(pos + 2) ^ (mask >> 16));
                const Mapping candidate {ip, port};
                if (!ip || !port || (result && (*result != candidate)))
                    return std::nullopt;
                result = candidate;
            }
            pos += (len + 3U) & ~3U;
        }
        return result;
    }
}
