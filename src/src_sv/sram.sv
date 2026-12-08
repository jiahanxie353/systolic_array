// Instantiate this wrapper twice for separate activation and weight memories.
module sram (
    input logic clk,
    input logic ram_csb, // Active-low chip select.
    input logic ram_web, // 0: write; 1: read.
    input logic [3:0] ram_addr,
    input logic [127:0] ram_din,
    output wire [127:0] ram_dout
);

    sram_128x16 u_ram (
        .clk0  (clk),
        .csb0  (ram_csb),
        .web0  (ram_web),
        .addr0 (ram_addr),
        .din0  (ram_din),
        .dout0 (ram_dout)
    );

endmodule
