// Two independent OpenRAM SRAMs connected directly to the existing array.
// The testbench drives all memory controls, reset, and start; no feeder FSM.
module sram_top (
    input  logic         clk,
    input  logic         rst,
    input  logic         start,
    input  logic         a_csb,
    input  logic         a_web,
    input  logic [3:0]   a_addr,
    input  logic [127:0] a_din,
    input  logic         b_csb,
    input  logic         b_web,
    input  logic [3:0]   b_addr,
    input  logic [127:0] b_din,
    output wire          done,
    output wire [1023:0] y_out,
    output wire [127:0]  a_dout,
    output wire [127:0]  b_dout
);
    wire [31:0] a_in [3:0];
    wire [31:0] b_in [3:0];
    wire [63:0] results [3:0][3:0];

    sram u_activations (
        .clk(clk), .ram_csb(a_csb), .ram_web(a_web),
        .ram_addr(a_addr), .ram_din(a_din), .ram_dout(a_dout)
    );

    sram u_weights (
        .clk(clk), .ram_csb(b_csb), .ram_web(b_web),
        .ram_addr(b_addr), .ram_din(b_din), .ram_dout(b_dout)
    );

    // Activation word k holds A[0][k], A[1][k], A[2][k], A[3][k].
    // Weight word k holds B[k][0], B[k][1], B[k][2], B[k][3].
    // Lane 0 is the least-significant 32 bits in both memories.
    for (genvar i = 0; i < 4; i++) begin : lanes
        assign a_in[i] = a_dout[32*i +: 32];
        assign b_in[i] = b_dout[32*i +: 32];
        for (genvar j = 0; j < 4; j++) begin : columns
            assign y_out[64*(4*i+j) +: 64] = results[i][j];
        end
    end

    top u_array (
        .clk(clk), .rst(rst), .start(start),
        .a_in(a_in), .b_in(b_in), .done(done), .y_out(results)
    );
endmodule
